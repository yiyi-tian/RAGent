#define _GNU_SOURCE
#include "server/worker_pool_internal.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static void remove_transfer(WorkerPool *pool, TransferSlot *slot)
{
    curl_multi_remove_handle(pool->multi, agent_http_handle(slot->transfer));
    agent_http_destroy(slot->transfer);
    slot->transfer = NULL;
}

static void finish_transfer(WorkerPool *pool, TransferSlot *slot, CURLcode result)
{
    Frame response = {0};
    int status = agent_http_complete(slot->transfer, &slot->task.item.frame, result, &response);
    remove_transfer(pool, slot);
    pool_complete_task(pool, &slot->task, slot->started_ns, &response, status);
    slot->ready = true;
}

static int publish_delta(void *context, const unsigned char *data, size_t length)
{
    TransferSlot *slot = context;
    if (worker_lifetime_cancelled(slot->task.item.lifetime)) {
        return -1;
    }
    unsigned char *copy = malloc(length);
    if (copy == NULL) {
        return -1;
    }
    memcpy(copy, data, length);
    WorkItem item = {
        .connection_id = slot->task.item.connection_id,
        .frame = {
            .type = MESSAGE_TEXT_DELTA,
            .request_id = slot->task.item.frame.request_id,
            .body = copy,
            .body_length = length,
        },
    };
    if (pool_publish_result(slot->pool, &item, false) != 1) {
        frame_destroy(&item.frame);
        return -1;
    }
    return 0;
}

static void submit_transfer(WorkerPool *pool, TransferSlot *slot)
{
    uint64_t dispatched_ns = pool_monotonic_ns();
#ifdef RAGENT_TESTING
    pool_delay_test_request(slot->task.item.frame.request_id);
#endif
    slot->started_ns = pool_monotonic_ns();
    Frame response = {0};
    unsigned remaining_ms;
    int status = pool_task_budget(pool, &slot->task, dispatched_ns, slot->started_ns,
                             &remaining_ms, &response);
    if (status == 1) {
        status = agent_http_prepare(&slot->task.item.frame, remaining_ms,
                                    &slot->transfer, &response);
    }
    if (status == 1) {
        if (slot->task.item.frame.stream) {
            slot->pool = pool;
            agent_http_set_stream(slot->transfer, publish_delta, slot);
        }
        CURL *handle = agent_http_handle(slot->transfer);
        curl_easy_setopt(handle, CURLOPT_PRIVATE, slot);
        CURLMcode added = curl_multi_add_handle(pool->multi, handle);
        if (added == CURLM_OK) {
            return;
        }
        fprintf(stderr, "加入上游传输失败: %s\n", curl_multi_strerror(added));
        agent_http_destroy(slot->transfer);
        slot->transfer = NULL;
        status = -1;
    }
    pool_complete_task(pool, &slot->task, slot->started_ns, &response, status);
    slot->ready = true;
}

static bool advance_slots(WorkerPool *pool)
{
    bool may_dispatch = true;
    for (unsigned i = 0; i < pool->slot_count; ++i) {
        TransferSlot *slot = &pool->slots[i];
        if (slot->transfer != NULL &&
            worker_lifetime_cancelled(slot->task.item.lifetime)) {
            remove_transfer(pool, slot);
            pool_discard_task(pool, &slot->task.item);
        }
        if (slot->ready) {
            int published = pool_publish_result(pool, &slot->task.item, false);
            if (published < 0) {
                return false;
            }
            slot->ready = published == 0;
        }
        if (may_dispatch && slot->transfer == NULL && !slot->ready) {
            int taken = pool_take_task(pool, &slot->task, false);
            if (taken < 0) {
                return false;
            }
            may_dispatch = taken == 1;
            if (may_dispatch) {
                if (worker_lifetime_cancelled(slot->task.item.lifetime)) {
                    pool_discard_task(pool, &slot->task.item);
                } else {
                    submit_transfer(pool, slot);
                }
            }
        }
    }
    pthread_mutex_lock(&pool->mutex);
    bool working = !pool->stopping;
    pthread_mutex_unlock(&pool->mutex);
    return working;
}

void *upstream_worker_main(void *argument)
{
    WorkerPool *pool = argument;
    while (advance_slots(pool)) {
        int running;
        CURLMcode status = curl_multi_perform(pool->multi, &running);
        int pending;
        CURLMsg *message;
        bool completed = false;
        while ((message = curl_multi_info_read(pool->multi, &pending)) != NULL) {
            if (message->msg == CURLMSG_DONE) {
                char *context = NULL;
                curl_easy_getinfo(message->easy_handle, CURLINFO_PRIVATE, &context);
                TransferSlot *slot = (TransferSlot *)context;
                finish_transfer(pool, slot, message->data.result);
                completed = true;
            }
        }
        if (status != CURLM_OK) {
            fprintf(stderr, "推进上游传输失败: %s\n", curl_multi_strerror(status));
            for (unsigned i = 0; i < pool->slot_count; ++i) {
                if (pool->slots[i].transfer != NULL) {
                    finish_transfer(pool, &pool->slots[i], CURLE_FAILED_INIT);
                }
            }
            continue;
        }
        if (completed) {
            continue;
        }
        pthread_mutex_lock(&pool->mutex);
        bool can_publish = pool->result_count < pool->result_capacity;
        bool queued = pool->task_count != 0;
        pthread_mutex_unlock(&pool->mutex);
        bool immediate = false;
        for (unsigned i = 0; i < pool->slot_count; ++i) {
            const TransferSlot *slot = &pool->slots[i];
            if ((slot->ready && can_publish) ||
                (slot->transfer == NULL && !slot->ready && queued)) {
                immediate = true;
                break;
            }
        }
        if (!immediate) {
            status = curl_multi_poll(pool->multi, NULL, 0, 1000, NULL);
            if (status != CURLM_OK) {
                fprintf(stderr, "等待上游传输失败: %s\n", curl_multi_strerror(status));
                struct timespec pause = {.tv_nsec = 10000000};
                while (nanosleep(&pause, &pause) != 0 && errno == EINTR) {
                }
            }
        }
    }
    for (unsigned i = 0; i < pool->slot_count; ++i) {
        TransferSlot *slot = &pool->slots[i];
        if (slot->transfer != NULL) {
            remove_transfer(pool, slot);
            frame_destroy(&slot->task.item.frame);
            worker_lifetime_release(slot->task.item.lifetime);
            --pool->active_count;
        } else if (slot->ready) {
            frame_destroy(&slot->task.item.frame);
        }
    }
    return NULL;
}
