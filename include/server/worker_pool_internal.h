#ifndef RAGENT_WORKER_POOL_INTERNAL_H
#define RAGENT_WORKER_POOL_INTERNAL_H

#include "server/agent_http.h"
#include "server/worker_pool.h"

#include <pthread.h>

typedef struct {
    WorkItem item;
    uint64_t enqueued_ns;
} QueuedTask;

typedef struct {
    QueuedTask task;
    WorkerPool *pool;
    uint64_t started_ns;
    AgentHttpTransfer *transfer;
    bool ready;
} TransferSlot;

struct WorkerPool {
    pthread_mutex_t mutex;
    pthread_cond_t tasks_ready;
    pthread_cond_t result_space;
    pthread_t *threads;
    CURLM *multi;
    TransferSlot *slots;
    unsigned slot_count;
    unsigned started;
    QueuedTask *tasks;
    size_t task_capacity;
    size_t task_head;
    size_t task_count;
    WorkItem *results;
    size_t result_capacity;
    size_t result_head;
    size_t result_count;
    bool stopping;
    size_t active_count;
    unsigned timeout_ms;
    unsigned queue_timeout_ms;
#ifdef RAGENT_TESTING
    unsigned waiting_results;
#endif
    int event_fd;
};

uint64_t pool_monotonic_ns(void);
int pool_take_task(WorkerPool *pool, QueuedTask *task, bool wait);
void pool_discard_task(WorkerPool *pool, WorkItem *item);
int pool_task_budget(WorkerPool *pool, QueuedTask *task, uint64_t dispatched_ns,
                        uint64_t started_ns, unsigned *remaining_ms, Frame *response);
void pool_complete_task(WorkerPool *pool, QueuedTask *task, uint64_t started_ns,
                          Frame *response, int status);
int pool_publish_result(WorkerPool *pool, WorkItem *item, bool wait);
#ifdef RAGENT_TESTING
void pool_delay_test_request(uint64_t request_id);
#endif
void *upstream_worker_main(void *argument);

#endif
