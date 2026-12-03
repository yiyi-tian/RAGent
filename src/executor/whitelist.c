#define _GNU_SOURCE
#include "executor/rules.h"

#include <errno.h>
#include <fcntl.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <unistd.h>

static const char *const catalog[] = {
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "grep",
    "find",
    "echo",
    "printf",
    "wc",
    "git",
    NULL,
};
static ObserverWhitelist current;
static bool loaded;
static json_object *configured_rules;

const char *const *observer_catalog(void)
{
    return catalog;
}

int observer_name_index(const char *name)
{
    for (unsigned index = 0; index < OBSERVER_COUNT; ++index) {
        if (strcmp(name, catalog[index]) == 0) {
            return (int)index;
        }
    }
    return -1;
}

static int invalid(ObserverWhitelist *state, const char *message)
{
    state->valid = false;
    state->enabled = 0;
    snprintf(state->error, sizeof(state->error), "%s", message);
    return -1;
}

static bool owned_file(int fd, struct stat *info)
{
    return fstat(fd, info) == 0 && S_ISREG(info->st_mode) && info->st_uid == getuid()
        && (info->st_mode & 0022) == 0;
}

static bool same_version(const ObserverWhitelist *left, const ObserverWhitelist *right)
{
    return left->valid == right->valid && left->missing == right->missing
        && left->enabled == right->enabled && left->revision == right->revision
        && left->metadata.st_dev == right->metadata.st_dev
        && left->metadata.st_ino == right->metadata.st_ino
        && left->metadata.st_size == right->metadata.st_size
        && left->metadata.st_mtim.tv_sec == right->metadata.st_mtim.tv_sec
        && left->metadata.st_mtim.tv_nsec == right->metadata.st_mtim.tv_nsec
        && left->metadata.st_ctim.tv_sec == right->metadata.st_ctim.tv_sec
        && left->metadata.st_ctim.tv_nsec == right->metadata.st_ctim.tv_nsec
        && strcmp(left->error, right->error) == 0;
}

static int load_file(int directory, ObserverWhitelist *state, json_object **rules)
{
    memset(state, 0, sizeof(*state));
    int fd = openat(directory, "rules.yaml",
        O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
        if (errno == ENOENT) {
            state->valid = true;
            state->missing = true;
            state->enabled = OBSERVER_DEFAULT_MASK;
            *rules = rules_defaults(state->enabled);
            return 0;
        }
        return invalid(state, "无法读取白名单，文件须为当前用户持有的普通文件，不能为符号链接");
    }
    if (!owned_file(fd, &state->metadata)) {
        close(fd);
        return invalid(state, "白名单归属、权限或类型非法");
    }
    char data[8193];
    size_t used = 0;
    while (used < sizeof(data)) {
        ssize_t count = read(fd, data + used, sizeof(data) - used);
        if (count < 0 && errno == EINTR) {
            continue;
        }
        if (count < 0) {
            close(fd);
            return invalid(state, "读取白名单失败");
        }
        if (count == 0) {
            break;
        }
        used += (size_t)count;
    }
    close(fd);
    state->revision = UINT64_C(14695981039346656037);
    for (size_t index = 0; index < used; ++index) {
        state->revision ^= (unsigned char)data[index];
        state->revision *= UINT64_C(1099511628211);
    }
    if (used >= sizeof(data) || memchr(data, '\0', used) != NULL) {
        return invalid(state, "白名单超过8 KiB或包含NUL字符");
    }
    data[used] = '\0';
    *rules = rules_parse(data, used, state->error, sizeof(state->error));
    if (*rules == NULL) {
        return -1;
    }
    if (!rules_validate(*rules, &state->enabled)) {
        json_object_put(*rules);
        *rules = NULL;
        return invalid(state, "rules.yaml 含非法字段、规则或冲突");
    }
    state->valid = true;
    return 0;
}

int rules_load_at(int directory, ObserverWhitelist *state)
{
    json_object *rules = NULL;
    int status = load_file(directory, state, &rules);
    json_object_put(rules);
    return status;
}

int observer_whitelist_path(char *path, size_t capacity)
{
    struct passwd *account = getpwuid(getuid());
    if (account == NULL || snprintf(path, capacity, "%s/.config/ragent/rules.yaml",
            account->pw_dir) >= (int)capacity) {
        errno = ENAMETOOLONG;
        return -1;
    }
    return 0;
}

static int config_directory(bool create)
{
    struct passwd *account = getpwuid(getuid());
    if (account == NULL) {
        return -1;
    }
    int parent = open(account->pw_dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    const char *parts[] = {
        ".config",
        "ragent",
    };
    for (unsigned index = 0; parent >= 0 && index < 2; ++index) {
        if (create && mkdirat(parent, parts[index], 0700) != 0 && errno != EEXIST) {
            close(parent);
            return -1;
        }
        int next = openat(parent, parts[index], O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
        int saved = errno;
        close(parent);
        if (next < 0) {
            errno = saved;
            return -1;
        }
        struct stat info;
        if (fstat(next, &info) != 0 || info.st_uid != getuid() || (info.st_mode & 0022) != 0) {
            close(next);
            errno = EPERM;
            return -1;
        }
        parent = next;
    }
    return parent;
}

void observer_whitelist_reload(void)
{
    json_object_put(configured_rules);
    configured_rules = NULL;
    int directory = config_directory(false);
    if (directory < 0) {
        memset(&current, 0, sizeof(current));
        if (errno == ENOENT) {
            current.valid = true;
            current.missing = true;
            current.enabled = OBSERVER_DEFAULT_MASK;
            configured_rules = rules_defaults(current.enabled);
        } else {
            invalid(&current, "白名单配置目录不可访问、归属错误或允许其他用户写入");
        }
    } else {
        load_file(directory, &current, &configured_rules);
        close(directory);
    }
    loaded = true;
}

const ObserverWhitelist *observer_whitelist_current(void)
{
    if (!loaded) {
        observer_whitelist_reload();
    }
    return &current;
}

const json_object *rules_current(void)
{
    observer_whitelist_current();
    return configured_rules;
}

const char *const *observer_enabled_names(void)
{
    static const char *names[OBSERVER_COUNT + 1];
    const ObserverWhitelist *state = observer_whitelist_current();
    unsigned used = 0;
    for (unsigned index = 0; state->valid && index < OBSERVER_COUNT; ++index) {
        if ((state->enabled & (1U << index)) != 0) {
            names[used++] = catalog[index];
        }
    }
    names[used] = NULL;
    return names;
}

static int write_rules(int fd, json_object *rules)
{
    char *text = NULL;
    size_t length = 0;
    FILE *stream = open_memstream(&text, &length);
    if (stream == NULL) {
        return -1;
    }
    for (unsigned group = 0; group < RULE_GROUPS; ++group) {
        json_object *entries = json_object_object_get(rules, rule_groups[group]);
        size_t count = entries ? json_object_array_length(entries) : 0;
        fprintf(stream, "%s:%s\n", rule_groups[group], count == 0 ? " []" : "");
        for (size_t i = 0; i < count; ++i) {
            json_object *entry = json_object_array_get_idx(entries, i);
            fprintf(stream, "  - %s\n", json_object_to_json_string_ext(entry,
                JSON_C_TO_STRING_PLAIN | JSON_C_TO_STRING_NOSLASHESCAPE));
        }
    }
    int status = fclose(stream);
    if (status == 0 && length > 8192) {
        status = -1;
    }
    for (size_t offset = 0; status == 0 && offset < length;) {
        ssize_t count = write(fd, text + offset, length - offset);
        if (count < 0 && errno == EINTR) {
            continue;
        }
        if (count <= 0) {
            status = -1;
        } else {
            offset += (size_t)count;
        }
    }
    free(text);
    return status;
}

int rules_save_at(int directory, const ObserverWhitelist *expected, json_object *rules,
    bool reset, char *error, size_t capacity)
{
    unsigned enabled;
    if (!rules_validate(rules, &enabled)) {
        snprintf(error, capacity, "规则非法或与危险、禁止规则冲突");
        return -1;
    }
    int status = -1;
    int fd = -1;
    char temporary[80] = "";
    struct stat lock_info;
    int lock = openat(directory, "rules.yaml.lock",
        O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (lock < 0 || !owned_file(lock, &lock_info) || flock(lock, LOCK_EX | LOCK_NB) != 0) {
        snprintf(error, capacity, "白名单被其他进程修改，或锁文件不安全；未写入");
        goto cleanup;
    }
    ObserverWhitelist latest;
    rules_load_at(directory, &latest);
    const char *filename = "rules.yaml";
    if (!same_version(&latest, expected)) {
        snprintf(error, capacity, "白名单在确认期间已变化，请重新提出修改；未覆盖其他客户端配置");
        goto cleanup;
    }
    /* reset只修复普通文件中的内容错误，不替换符号链接、不安全权限或特殊文件。 */
    int existing = openat(directory, filename,
        O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if (existing >= 0) {
        struct stat info;
        bool safe = owned_file(existing, &info);
        close(existing);
        if (!safe) {
            snprintf(error, capacity, "白名单文件不安全，请先修复归属、权限或文件类型");
            goto cleanup;
        }
    } else if (errno != ENOENT) {
        snprintf(error, capacity, "白名单文件不可安全替换");
        goto cleanup;
    }
    if ((!latest.valid && !reset) || (enabled & ~OBSERVER_DEFAULT_MASK) != 0) {
        snprintf(error, capacity, "白名单配置非法，未写入");
        goto cleanup;
    }
    unsigned long nonce;
    if (getrandom(&nonce, sizeof(nonce), 0) != sizeof(nonce)) {
        snprintf(error, capacity, "生成临时文件名失败");
        goto cleanup;
    }
    snprintf(temporary, sizeof(temporary), ".rules-%ld-%lx", (long)getpid(), nonce);
    fd = openat(directory, temporary, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) {
        snprintf(error, capacity, "创建白名单临时文件失败：%s", strerror(errno));
        goto cleanup;
    }
    if (write_rules(fd, rules) != 0) {
        snprintf(error, capacity, "rules.yaml 超过 8 KiB 或写入失败");
        goto cleanup;
    }
    if (fsync(fd) != 0 || renameat(directory, temporary, directory, filename) != 0) {
        snprintf(error, capacity, "发布白名单失败：%s", strerror(errno));
        goto cleanup;
    }
    temporary[0] = '\0';
    if (fsync(directory) != 0) {
        snprintf(error, capacity, "白名单已替换，但目录同步失败：%s", strerror(errno));
        status = 1;
    } else {
        status = 0;
    }
cleanup:
    if (fd >= 0) {
        close(fd);
    }
    if (temporary[0] != '\0') {
        unlinkat(directory, temporary, 0);
    }
    if (lock >= 0) {
        close(lock);
    }
    return status;
}

int rules_save(const ObserverWhitelist *expected, json_object *rules, bool reset,
               char *error, size_t capacity)
{
    int directory = config_directory(true);
    if (directory < 0) {
        snprintf(error, capacity, "配置目录不可安全访问：%s", strerror(errno));
        return -1;
    }
    int status = rules_save_at(directory, expected, rules, reset, error, capacity);
    close(directory);
    observer_whitelist_reload();
    return status;
}

int observer_whitelist_save(const ObserverWhitelist *expected, unsigned enabled,
    bool reset, char *error, size_t capacity)
{
    json_object *rules = NULL;
    if (reset || rules_current() == NULL) {
        rules = rules_defaults(enabled);
    } else {
        if (json_object_deep_copy((json_object *)rules_current(), &rules, NULL) != 0) {
            return -1;
        }
        json_object *safe = json_object_object_get(rules, rule_groups[RULE_SAFE]);
        json_object *updated = json_object_new_array();
        for (size_t i = 0; safe && i < json_object_array_length(safe); ++i) {
            json_object *entry = json_object_array_get_idx(safe, i);
            if (!json_object_is_type(entry, json_type_string) ||
                observer_name_index(json_object_get_string(entry)) < 0) {
                json_object_array_add(updated, json_object_get(entry));
            }
        }
        for (unsigned i = 0; i < OBSERVER_COUNT; ++i) {
            if (enabled & (1U << i)) {
                json_object_array_add(updated, json_object_new_string(catalog[i]));
            }
        }
        json_object_object_add(rules, rule_groups[RULE_SAFE], updated);
    }
    int status = rules_save(expected, rules, reset, error, capacity);
    json_object_put(rules);
    return status;
}

json_object *observer_whitelist_describe(const ObserverWhitelist *state)
{
    json_object *body = json_object_new_object();
    json_object *available = json_object_new_array();
    json_object *enabled = json_object_new_array();
    for (unsigned index = 0; index < OBSERVER_COUNT; ++index) {
        json_object_array_add(available, json_object_new_string(catalog[index]));
        if (state->valid && (state->enabled & (1U << index)) != 0) {
            json_object_array_add(enabled, json_object_new_string(catalog[index]));
        }
    }
    if (rules_current() != NULL) {
        json_object_object_add(body, "rules", json_object_get(configured_rules));
    }
    json_object_object_add(body, "catalog", available);
    json_object_object_add(body, "enabled", enabled);
    json_object_object_add(body, "valid", json_object_new_boolean(state->valid));
    json_object_object_add(body, "using_defaults", json_object_new_boolean(state->missing));
    if (!state->valid) {
        json_object_object_add(body, "error", json_object_new_string(state->error));
    }
    return body;
}

int observer_whitelist_prepare(json_object *request, const ObserverWhitelist *state,
    unsigned *enabled, bool *reset, bool *show, char *error, size_t capacity)
{
    *reset = false;
    *show = false;
    *enabled = state->enabled;
    if (!json_object_is_type(request, json_type_object)) {
        snprintf(error, capacity, "白名单管理请求必须是对象");
        return -1;
    }
    json_object *operation = json_object_object_get(request, "action");
    const char *action = json_object_get_string(operation);
    if (!json_object_is_type(operation, json_type_string) || action == NULL
        || strlen(action) != (size_t)json_object_get_string_len(operation)) {
        snprintf(error, capacity, "白名单管理请求非法");
        return -1;
    }
    json_object *add = json_object_object_get(request, "add");
    json_object *remove = json_object_object_get(request, "remove");
    json_object_object_foreach(request, key, value) {
        (void)value;
        if (strcmp(key, "action") != 0 && strcmp(key, "add") != 0 && strcmp(key, "remove") != 0) {
            snprintf(error, capacity, "白名单管理不接受路径、授权或其他额外字段");
            return -1;
        }
    }
    if (strcmp(action, "show") == 0 || strcmp(action, "reset") == 0) {
        if (add != NULL || remove != NULL) {
            snprintf(error, capacity, "查看或重置白名单不接受增删列表");
            return -1;
        }
        *show = strcmp(action, "show") == 0;
        *reset = !*show;
        if (*reset) {
            *enabled = OBSERVER_DEFAULT_MASK;
        }
        return 0;
    }
    if (strcmp(action, "update") != 0 || !state->valid) {
        snprintf(error, capacity, "操作未知或白名单配置非法，请先检查或reset");
        return -1;
    }
    json_object *lists[] = {
        add,
        remove,
    };
    unsigned masks[2] = {0, 0};
    for (unsigned list = 0; list < 2; ++list) {
        if (lists[list] == NULL) {
            continue;
        }
        if (!json_object_is_type(lists[list], json_type_array)
            || json_object_array_length(lists[list]) > OBSERVER_COUNT) {
            snprintf(error, capacity, "增删列表必须为最多11项的数组");
            return -1;
        }
        for (size_t item = 0; item < json_object_array_length(lists[list]); ++item) {
            json_object *value = json_object_array_get_idx(lists[list], item);
            const char *name = json_object_get_string(value);
            int index = name == NULL ? -1 : observer_name_index(name);
            if (!json_object_is_type(value, json_type_string) || index < 0
                || strlen(name) != (size_t)json_object_get_string_len(value)) {
                snprintf(error, capacity,
                    "未指定类别时仅能增删内置观察命令。其他程序请指定规则类别，"
                    "例如：/rules add conditional_commands touch notes.txt。"
                    "输入 /rules help 查看类别和完整用法。");
                return -1;
            }
            if (list == 0 && (state->enabled & (1U << index)) == 0) {
                char path[128];
                snprintf(path, sizeof(path), "/usr/bin/%s", name);
                struct stat info;
                if (stat(path, &info) != 0 || !S_ISREG(info.st_mode) || info.st_uid != 0
                    || (info.st_mode & 0022) != 0 || access(path, X_OK) != 0) {
                    snprintf(error, capacity, "可信系统程序不存在或权限不安全：%s", name);
                    return -1;
                }
            }
            masks[list] |= 1U << index;
        }
    }
    if ((masks[0] & masks[1]) != 0) {
        snprintf(error, capacity, "同一命令不能同时加入和移除");
        return -1;
    }
    *enabled = (state->enabled | masks[0]) & ~masks[1];
    return 0;
}
