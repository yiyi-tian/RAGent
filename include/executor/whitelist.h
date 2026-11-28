#ifndef RAGENT_EXECUTOR_WHITELIST_H
#define RAGENT_EXECUTOR_WHITELIST_H

#include <json-c/json.h>
#include <stdbool.h>
#include <stdint.h>
#include <sys/stat.h>

#define OBSERVER_COUNT 11U
#define OBSERVER_DEFAULT_MASK ((1U << OBSERVER_COUNT) - 1U)

typedef struct {
    unsigned enabled;
    uint64_t revision;
    struct stat metadata;
    bool valid;
    bool missing;
    char error[192];
} ObserverWhitelist;

const char *const *observer_catalog(void);
int observer_name_index(const char *name);
/* 返回本进程快照；首次读取时加载。宿主机隔离后只能使用已加载快照。 */
const ObserverWhitelist *observer_whitelist_current(void);
void observer_whitelist_reload(void);
const char *const *observer_enabled_names(void);
int observer_whitelist_path(char *path, size_t capacity);
/* directory由调用者持有；返回值写入state，非法内容不使用默认名单。 */
int observer_whitelist_load_at(int directory, ObserverWhitelist *state);
/* reset可修复内容错误；比较确认前快照。返回0成功、-1未替换、1已替换但同步失败。 */
int observer_whitelist_save_at(int directory, const ObserverWhitelist *expected,
    unsigned enabled, bool reset, char *error, size_t capacity);
int observer_whitelist_save(const ObserverWhitelist *expected, unsigned enabled,
    bool reset, char *error, size_t capacity);
/* 返回配置描述对象，由调用者释放。 */
json_object *observer_whitelist_describe(const ObserverWhitelist *state);
/* 只验证管理请求并计算变更，不执行程序；失败原因写入error。 */
int observer_whitelist_prepare(json_object *request, const ObserverWhitelist *state,
    unsigned *enabled, bool *reset, bool *show, char *error, size_t capacity);

#endif
