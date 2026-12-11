#define _GNU_SOURCE
#include "server/worker_pool.h"
#include "server/worker_pool_internal.h"

#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdatomic.h>
#include <time.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <unistd.h>

struct WorkerLifetime {
    atomic_uint references;
    atomic_bool cancelled;
};

WorkerLifetime *worker_lifetime_create(void)
{
    WorkerLifetime *lifetime = malloc(sizeof(*lifetime));
    if (lifetime != NULL) {
        atomic_init(&lifetime->references, 1);
        atomic_init(&lifetime->cancelled, false);
    }
    return lifetime;
}

void worker_lifetime_cancel(WorkerLifetime *lifetime)
{
    if (lifetime != NULL) {
        atomic_store(&lifetime->cancelled, true);
    }
}

bool worker_lifetime_cancelled(const WorkerLifetime *lifetime)
{
    return lifetime != NULL && atomic_load(&lifetime->cancelled);
}

void worker_lifetime_release(WorkerLifetime *lifetime)
{
    if (lifetime != NULL && atomic_fetch_sub(&lifetime->references, 1) == 1) {
        free(lifetime);
    }
}

uint64_t pool_monotonic_ns(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return 0;
    }
    return (uint64_t)now.tv_sec * 1000000000ULL + (uint64_t)now.tv_nsec;
}

static void log_task_event(const WorkItem *item, const char *event)
{
    if (getenv("RAGENT_METRICS") != NULL) {
        fprintf(stderr, "[TASK] conn=%llu req=%llu event=%s ns=%llu\n",
                (unsigned long long)item->connection_id,
                (unsigned long long)item->frame.request_id,
                event, (unsigned long long)pool_monotonic_ns());
    }
}

static void notify_network(WorkerPool *pool)
{
    uint64_t one = 1;
    ssize_t result;
    do {
        result = write(pool->event_fd, &one, sizeof(one));
    } while (result < 0 && errno == EINTR);
    /* 计数器饱和时本身已处于可读状态。 */
    if (result < 0 && errno != EAGAIN) {
        fprintf(stderr, "eventfd通知失败: %d\n", errno);
    }
}

/* 带上游时由同一个线程驱动全部传输；固定响应仍使用普通工作线程。 */
void worker_pool_wake(WorkerPool *pool)
{
    if (pool != NULL && pool->multi != NULL) {
        curl_multi_wakeup(pool->multi);
    }
}

int pool_take_task(WorkerPool *pool, QueuedTask *task, bool wait)
{
    pthread_mutex_lock(&pool->mutex);
    while (wait && !pool->stopping && pool->task_count == 0) {
        pthread_cond_wait(&pool->tasks_ready, &pool->mutex);
    }
    if (pool->stopping) {
        pthread_mutex_unlock(&pool->mutex);
        return -1;
    }
    if (pool->task_count == 0) {
        pthread_mutex_unlock(&pool->mutex);
        return 0;
    }
    *task = pool->tasks[pool->task_head];
    pool->task_head = (pool->task_head + 1) % pool->task_capacity;
    --pool->task_count;
    ++pool->active_count;
    pthread_mutex_unlock(&pool->mutex);
    return 1;
}

void pool_discard_task(WorkerPool *pool, WorkItem *item)
{
    log_task_event(item, "discarded");
    fprintf(stderr, "[INFO] conn=%llu req=%llu stage=discard reason=disconnect\n",
            (unsigned long long)item->connection_id,
            (unsigned long long)item->frame.request_id);
    frame_destroy(&item->frame);
    worker_lifetime_release(item->lifetime);
    pthread_mutex_lock(&pool->mutex);
    --pool->active_count;
    pthread_mutex_unlock(&pool->mutex);
}

/* 计算从入队起生效的预算；已过期的任务不会加入 multi。 */
int pool_task_budget(WorkerPool *pool, QueuedTask *task, uint64_t dispatched_ns,
                        uint64_t started_ns, unsigned *remaining_ms, Frame *response)
{
    uint64_t enqueued_ns = task->enqueued_ns;
    const Frame *request = &task->item.frame;
    if (started_ns == 0 || enqueued_ns == 0 || dispatched_ns == 0) {
        return frame_make_error(request->request_id, "INTERNAL_ERROR",
                                "无法读取请求时钟", response);
    }
    if (pool->queue_timeout_ms != 0 &&
        (dispatched_ns - enqueued_ns) / 1000000ULL >= pool->queue_timeout_ms) {
        return frame_make_error(request->request_id, "SERVER_BUSY",
                                "请求排队超过等待预算，未执行", response);
    }
    uint64_t elapsed_ms = (started_ns - enqueued_ns) / 1000000ULL;
    if (elapsed_ms >= pool->timeout_ms) {
        return frame_make_error(request->request_id, "UPSTREAM_TIMEOUT",
                                "请求排队后已超过时限，未执行", response);
    }
    *remaining_ms = pool->timeout_ms - (unsigned)elapsed_ms;
    return 1;
}

void pool_complete_task(WorkerPool *pool, QueuedTask *task, uint64_t started_ns,
                          Frame *response, int status)
{
    WorkItem *item = &task->item;
    pthread_mutex_lock(&pool->mutex);
    --pool->active_count;
    log_task_event(item, "completed");
    size_t queued = pool->task_count;
    size_t active = pool->active_count;
    size_t results = pool->result_count;
    pthread_mutex_unlock(&pool->mutex);
    if (getenv("RAGENT_METRICS") != NULL && task->enqueued_ns != 0 && started_ns != 0) {
        fprintf(stderr,
                "[PERF] conn=%llu req=%llu queue_ms=%.3f http_ms=%.3f "
                "queued=%zu active=%zu results=%zu\n",
                (unsigned long long)item->connection_id,
                (unsigned long long)item->frame.request_id,
                (started_ns - task->enqueued_ns) / 1000000.0,
                (pool_monotonic_ns() - started_ns) / 1000000.0, queued, active, results);
    }
    uint64_t request_id = item->frame.request_id;
    frame_destroy(&item->frame);
    worker_lifetime_release(item->lifetime);
    item->lifetime = NULL;
    if (status != 0 &&
        frame_make_error(request_id, "INTERNAL_ERROR", "处理请求失败", response) != 0) {
        response->request_id = request_id;
    }
    item->frame = *response;
}

/* 0 表示结果队列已满，multi 将结果暂存于原槽位，继续驱动其他连接。 */
int pool_publish_result(WorkerPool *pool, WorkItem *item, bool wait)
{
    pthread_mutex_lock(&pool->mutex);
    while (wait && !pool->stopping && pool->result_count == pool->result_capacity) {
#ifdef RAGENT_TESTING
        ++pool->waiting_results;
#endif
        pthread_cond_wait(&pool->result_space, &pool->mutex);
#ifdef RAGENT_TESTING
        --pool->waiting_results;
#endif
    }
    if (pool->stopping) {
        pthread_mutex_unlock(&pool->mutex);
        return -1;
    }
    if (pool->result_count == pool->result_capacity) {
        pthread_mutex_unlock(&pool->mutex);
        return 0;
    }
    size_t tail = (pool->result_head + pool->result_count) % pool->result_capacity;
    pool->results[tail] = *item;
    ++pool->result_count;
    notify_network(pool);
    pthread_mutex_unlock(&pool->mutex);
    return 1;
}

#ifdef RAGENT_TESTING
void pool_delay_test_request(uint64_t request_id)
{
    const char *delay_text = getenv("RAGENT_TEST_DELAY_MS");
    if (delay_text != NULL &&
        (getenv("RAGENT_TEST_DELAY_FIRST_ONLY") == NULL || request_id == 1)) {
        unsigned delay = (unsigned)strtoul(delay_text, NULL, 10);
        fprintf(stderr,
                "[TEST] stage=task_start req=%llu\n",
                (unsigned long long)request_id);
        struct timespec pause = {
            .tv_sec = delay / 1000,
            .tv_nsec = (long)(delay % 1000) * 1000000L,
        };
        while (nanosleep(&pause, &pause) != 0 && errno == EINTR) {
        }
    }
}
#endif

static void *worker_main(void *argument)
{
    WorkerPool *pool = argument;
    QueuedTask task;
    while (pool_take_task(pool, &task, true) == 1) {
        uint64_t dispatched_ns = pool_monotonic_ns();
#ifdef RAGENT_TESTING
        pool_delay_test_request(task.item.frame.request_id);
#endif
        if (worker_lifetime_cancelled(task.item.lifetime)) {
            pool_discard_task(pool, &task.item);
            continue;
        }
        uint64_t started_ns = pool_monotonic_ns();
        Frame response = {0};
        unsigned remaining_ms;
        int status = pool_task_budget(pool, &task, dispatched_ns, started_ns,
                                      &remaining_ms, &response);
        if (status == 1) {
            status = handle_fixed_request(&task.item.frame, &response);
        }
        pool_complete_task(pool, &task, started_ns, &response, status);
        if (pool_publish_result(pool, &task.item, true) < 0) {
            frame_destroy(&task.item.frame);
            break;
        }
    }
    return NULL;
}

WorkerPool *worker_pool_create(unsigned threads, unsigned task_capacity, unsigned result_capacity,
                               unsigned timeout_ms, unsigned queue_timeout_ms)
{
    WorkerPool *pool = calloc(1, sizeof(*pool));
    if (!pool) {
        return NULL;
    }
    pool->event_fd = -1;
    pool->timeout_ms = timeout_ms;
    pool->queue_timeout_ms = queue_timeout_ms;
    if (pthread_mutex_init(&pool->mutex, NULL) != 0) {
        goto fail_pool;
    }
    if (pthread_cond_init(&pool->tasks_ready, NULL) != 0) {
        goto fail_mutex;
    }
    if (pthread_cond_init(&pool->result_space, NULL) != 0) {
        goto fail_tasks_cond;
    }
    unsigned thread_count = threads;
    if (agent_http_enabled()) {
        pool->multi = curl_multi_init();
        pool->slots = calloc(threads, sizeof(*pool->slots));
        pool->slot_count = threads;
        if (pool->multi == NULL || pool->slots == NULL ||
            curl_multi_setopt(pool->multi, CURLMOPT_MAXCONNECTS, (long)threads) != CURLM_OK) {
            goto fail_ready;
        }
        thread_count = 1;
    }
    pool->threads = calloc(thread_count, sizeof(*pool->threads));
    pool->tasks = calloc(task_capacity, sizeof(*pool->tasks));
    pool->results = calloc(result_capacity, sizeof(*pool->results));
    pool->task_capacity = task_capacity;
    pool->result_capacity = result_capacity;
    pool->event_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (!pool->threads || !pool->tasks || !pool->results || pool->event_fd < 0) {
        goto fail_ready;
    }
    void *(*entry)(void *) = pool->multi == NULL ? worker_main : upstream_worker_main;
    for (; pool->started < thread_count; ++pool->started) {
        if (pthread_create(&pool->threads[pool->started], NULL, entry, pool) != 0) {
            goto fail_ready;
        }
    }
    return pool;
fail_ready:
    worker_pool_destroy(pool);
    return NULL;
fail_tasks_cond:
    pthread_cond_destroy(&pool->tasks_ready);
fail_mutex:
    pthread_mutex_destroy(&pool->mutex);
fail_pool:
    free(pool);
    return NULL;
}

int worker_pool_event_fd(const WorkerPool *pool)
{
    return pool->event_fd;
}

bool worker_pool_submit(WorkerPool *pool, WorkItem *item)
{
    pthread_mutex_lock(&pool->mutex);
    if (pool->stopping || pool->task_count == pool->task_capacity) {
        pthread_mutex_unlock(&pool->mutex);
        return false;
    }
    size_t tail = (pool->task_head + pool->task_count) % pool->task_capacity;
    pool->tasks[tail].enqueued_ns = pool_monotonic_ns();
    if (item->lifetime != NULL) {
        atomic_fetch_add(&item->lifetime->references, 1);
    }
    pool->tasks[tail].item = *item;
    item->frame.body = NULL;
    ++pool->task_count;
    log_task_event(item, "accepted");
    pthread_cond_signal(&pool->tasks_ready);
    pthread_mutex_unlock(&pool->mutex);
    worker_pool_wake(pool);
    return true;
}

int worker_pool_expire(WorkerPool *pool, WorkItem *item, int *wait_ms)
{
    if (pool->queue_timeout_ms == 0) {
        return 0;
    }

    pthread_mutex_lock(&pool->mutex);
    if (pool->task_count == 0) {
        pthread_mutex_unlock(&pool->mutex);
        return 0;
    }
    QueuedTask *head = &pool->tasks[pool->task_head];
    uint64_t now = pool_monotonic_ns();
    uint64_t budget_ns = (uint64_t)pool->queue_timeout_ms * 1000000ULL;
    if (now == 0 || head->enqueued_ns == 0) {
        pthread_mutex_unlock(&pool->mutex);
        return 0;
    }
    uint64_t elapsed_ns = now - head->enqueued_ns;
    if (elapsed_ns < budget_ns) {
        int remaining_ms = (int)((budget_ns - elapsed_ns + 999999ULL) / 1000000ULL);
        if (remaining_ms < *wait_ms) {
            *wait_ms = remaining_ms;
        }
        pthread_mutex_unlock(&pool->mutex);
        return 0;
    }

    *item = head->item;
    pool->task_head = (pool->task_head + 1) % pool->task_capacity;
    --pool->task_count;
    pthread_mutex_unlock(&pool->mutex);

    uint64_t id = item->frame.request_id;
    log_task_event(item, "queue_expired");
    frame_destroy(&item->frame);
    worker_lifetime_release(item->lifetime);
    item->lifetime = NULL;
    if (frame_make_error(id, "SERVER_BUSY", "请求排队超过等待预算，未执行", &item->frame) != 0) {
        return -1;
    }
    return 1;
}

bool worker_pool_take(WorkerPool *pool, WorkItem *item)
{
    pthread_mutex_lock(&pool->mutex);
    if (pool->result_count == 0) {
        pthread_mutex_unlock(&pool->mutex);
        return false;
    }
    *item = pool->results[pool->result_head];
    pool->result_head = (pool->result_head + 1) % pool->result_capacity;
    bool was_full = pool->result_count == pool->result_capacity;
    --pool->result_count;
    pthread_cond_signal(&pool->result_space);
    pthread_mutex_unlock(&pool->mutex);
    if (was_full) {
        worker_pool_wake(pool);
    }
    return true;
}

bool worker_pool_has_results(WorkerPool *pool)
{
    pthread_mutex_lock(&pool->mutex);
    bool has_results = pool->result_count != 0;
    pthread_mutex_unlock(&pool->mutex);
    return has_results;
}

void worker_pool_destroy(WorkerPool *pool)
{
    if (!pool) {
        return;
    }
    pthread_mutex_lock(&pool->mutex);
    pool->stopping = true;
    pthread_cond_broadcast(&pool->tasks_ready);
    pthread_cond_broadcast(&pool->result_space);
    pthread_mutex_unlock(&pool->mutex);
    worker_pool_wake(pool);
    for (unsigned i = 0; i < pool->started; ++i) {
        pthread_join(pool->threads[i], NULL);
    }
    if (getenv("RAGENT_METRICS") != NULL) {
        fprintf(stderr, "[POOL] shutdown queued=%zu active=%zu results=%zu\n",
                pool->task_count, pool->active_count, pool->result_count);
    }
    for (size_t i = 0; i < pool->task_count; ++i) {
        WorkItem *item = &pool->tasks[(pool->task_head + i) % pool->task_capacity].item;
        frame_destroy(&item->frame);
        worker_lifetime_release(item->lifetime);
    }
    for (size_t i = 0; i < pool->result_count; ++i) {
        frame_destroy(&pool->results[(pool->result_head + i) % pool->result_capacity].frame);
    }
    if (pool->event_fd >= 0) {
        close(pool->event_fd);
    }
    if (pool->multi != NULL) {
        curl_multi_cleanup(pool->multi);
    }
    free(pool->slots);
    free(pool->threads);
    free(pool->tasks);
    free(pool->results);
    pthread_cond_destroy(&pool->result_space);
    pthread_cond_destroy(&pool->tasks_ready);
    pthread_mutex_destroy(&pool->mutex);
    free(pool);
}

#ifdef RAGENT_TESTING
unsigned worker_pool_test_waiting_results(WorkerPool *pool)
{
    pthread_mutex_lock(&pool->mutex);
    unsigned count = pool->waiting_results;
    pthread_mutex_unlock(&pool->mutex);
    return count;
}
#endif
