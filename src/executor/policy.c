#define _GNU_SOURCE
#include "executor/policy_tree.h"
#include "executor/rules.h"

#include <errno.h>
#include <fcntl.h>
#include <linux/openat2.h>
#include <pwd.h>
#include <stdio.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <stdbool.h>
#include <fnmatch.h>
#include <stdlib.h>
#include <string.h>

extern const TSLanguage *tree_sitter_bash(void);

typedef struct {
    const char *source;
    int level;
    unsigned commands;
    bool forbidden;
    bool confirmation;
    bool outside;
    TSNode outside_operand;
    int workspace;
    const char *root;
    const char *cwd;
    json_object *risks;
    json_object *programs;
} Analysis;

static void risk(Analysis *analysis, int level, const char *reason)
{
    if (level > analysis->level) {
        analysis->level = level;
    }
    size_t count = json_object_array_length(analysis->risks);
    for (size_t index = 0; index < count; ++index) {
        const char *existing
            = json_object_get_string(json_object_array_get_idx(analysis->risks, index));
        if (strcmp(existing, reason) == 0) {
            return;
        }
    }
    json_object_array_add(analysis->risks, json_object_new_string(reason));
}

/* 说明静态识别出的操作对象；仅丰富展示，不改变策略等级与执行环境。 */
static void risk_target(Analysis *analysis, int level, const char *operation, const char *target)
{
    size_t capacity = strlen(operation) + strlen(target) + 16;
    char *description = malloc(capacity);
    if (description == NULL) {
        risk(analysis, level, operation);
        return;
    }
    snprintf(description, capacity, "%s：%s", operation, target);
    risk(analysis, level, description);
    free(description);
}

static bool type_is(TSNode node, const char *type)
{
    return strcmp(ts_node_type(node), type) == 0;
}

/* 这里只还原静态引号；任何展开都不能通过此函数进入宿主机执行计划。 */
static char *literal(TSNode node, const char *source)
{
    if (ts_node_is_null(node)) {
        return NULL;
    }
    const char *type = ts_node_type(node);
    if (strcmp(type, "command_name") == 0) {
        return literal(ts_node_named_child(node, 0), source);
    }
    if (strcmp(type, "word") != 0 && strcmp(type, "raw_string") != 0 && strcmp(type, "string") != 0
        && strcmp(type, "number") != 0) {
        return NULL;
    }
    uint32_t children = ts_node_named_child_count(node);
    for (uint32_t index = 0; index < children; ++index) {
        if (!type_is(ts_node_named_child(node, index), "string_content")) {
            return NULL;
        }
    }
    size_t start = ts_node_start_byte(node);
    size_t end = ts_node_end_byte(node);
    bool single = strcmp(type, "raw_string") == 0;
    bool quoted = single || strcmp(type, "string") == 0;
    if (quoted) {
        ++start;
        --end;
    }
    char *text = malloc(end - start + 1);
    if (text == NULL) {
        return NULL;
    }
    size_t written = 0;
    for (size_t index = start; index < end; ++index) {
        char value = source[index];
        if (!single && value == '\\' && index + 1 < end) {
            char next = source[index + 1];
            if (!quoted || next == '$' || next == '`' || next == '"' || next == '\\'
                || next == '\n') {
                ++index;
                if (next == '\n') {
                    continue;
                }
                value = next;
            }
        } else if (!quoted
            && (value == '$' || value == '`' || value == '~' || value == '{' || value == '}')) {
            free(text);
            return NULL;
        }
        text[written++] = value;
    }
    text[written] = '\0';
    return text;
}

static bool in_list(const char *value, const char *const list[])
{
    for (size_t index = 0; list[index] != NULL; ++index) {
        if (strcmp(value, list[index]) == 0) {
            return true;
        }
    }
    return false;
}

bool policy_workspace_reserved(const char *path)
{
    static const struct {
        const char *path;
        enum {
            MATCH_EXACT,
            MATCH_SUBTREE,
        } match;
    } rules[] = {
        { "/", MATCH_EXACT },
        { "/home", MATCH_EXACT },
        { "/tmp", MATCH_EXACT },
        { "/var", MATCH_EXACT },
        { "/bin", MATCH_SUBTREE },
        { "/boot", MATCH_SUBTREE },
        { "/dev", MATCH_SUBTREE },
        { "/etc", MATCH_SUBTREE },
        { "/lib", MATCH_SUBTREE },
        { "/lib64", MATCH_SUBTREE },
        { "/proc", MATCH_SUBTREE },
        { "/root", MATCH_SUBTREE },
        { "/run", MATCH_SUBTREE },
        { "/sbin", MATCH_SUBTREE },
        { "/sys", MATCH_SUBTREE },
        { "/usr", MATCH_SUBTREE },
    };
    for (size_t index = 0; index < sizeof(rules) / sizeof(rules[0]); ++index) {
        const char *reserved = rules[index].path;
        size_t length = strlen(reserved);
        if (strncmp(path, reserved, length) != 0) {
            continue;
        }
        if (path[length] == '\0' || (rules[index].match == MATCH_SUBTREE && path[length] == '/')) {
            return true;
        }
    }
    return false;
}

/* 仅规范化已支持的系统程序目录；工作区内的同名程序保留完整路径。 */
static const char *system_program_name(const char *path)
{
    if (strncmp(path, "/usr/bin/", 9) == 0) {
        return path + 9;
    }
    if (strncmp(path, "/bin/", 5) == 0) {
        return path + 5;
    }
    return path;
}

static void inspect_path(Analysis *analysis, const char *operand, bool executable)
{
    if (analysis->root == NULL || operand == NULL || analysis->outside) {
        return;
    }
    const char *path = operand;
    if (executable && path[0] != '~' && strchr(path, '/') == NULL) {
        return;
    }
    if (strncmp(path, "--", 2) == 0) {
        const char *value = strchr(path, '=');
        if (value == NULL) {
            return;
        }
        path = value + 1;
    }
    if (strncmp(path, "file://", 7) == 0) {
        path += 7;
    } else if (strstr(path, "://") != NULL) {
        return;
    }
    if (executable) {
        const char *bin = system_program_name(path);
        if (bin != path && *bin && strchr(bin, '/') == NULL && strcmp(bin, "..") != 0) {
            return;
        }
    }
    if (path[0] == '~' || strcmp(path, "..") == 0 || strncmp(path, "../", 3) == 0 ||
        strstr(path, "/../") != NULL ||
        (strlen(path) >= 3 && strcmp(path + strlen(path) - 3, "/..") == 0)) {
        analysis->outside = true;
        return;
    }
    char relative[4096];
    int length;
    if (path[0] == '/') {
        size_t root_length = strlen(analysis->root);
        if (strncmp(path, analysis->root, root_length) != 0 ||
            (path[root_length] != '\0' && path[root_length] != '/')) {
            analysis->outside = true;
            return;
        }
        path += root_length;
        while (*path == '/') {
            ++path;
        }
        length = snprintf(relative, sizeof(relative), "%s", *path ? path : ".");
    } else {
        if (!*path || path[0] == '-') {
            return;
        }
        length = snprintf(relative, sizeof(relative), "%s/%s", analysis->cwd, path);
    }
    if (length < 0 || (size_t)length >= sizeof(relative)) {
        analysis->outside = true;
        return;
    }
    struct open_how how = {
        .flags = O_PATH | O_CLOEXEC,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
    };
    for (;;) {
        int fd = (int)syscall(SYS_openat2, analysis->workspace, relative, &how, sizeof(how));
        if (fd >= 0) {
            close(fd);
            return;
        }
        if (errno == EXDEV || errno == ELOOP) {
            analysis->outside = true;
            return;
        }
        char *slash = strrchr(relative, '/');
        if (errno != ENOENT || slash == NULL) {
            return;
        }
        // 写入尚不存在的文件时，仍须检查现有父目录是否通过符号链接越界。
        *slash = '\0';
    }
}

static void inspect_path_node(TSNode node, Analysis *analysis, bool executable,
    const char *word)
{
    if (analysis->root == NULL || analysis->outside || ts_node_is_null(node)) {
        return;
    }
    TSNode operand = node;
    char *fallback = NULL;
    if (word == NULL) {
        if (type_is(node, "command_name")) {
            node = ts_node_named_child(node, 0);
        }
        size_t begin = ts_node_start_byte(node);
        size_t end = ts_node_end_byte(node);
        const char *start = analysis->source + begin;
        if (begin < end && *start == '"') {
            ++start;
            ++begin;
        }
        fallback = strndup(start, end - begin);
        word = fallback;
        if (word != NULL && (strcmp(word, "$HOME\"") == 0 || strcmp(word, "$HOME") == 0 ||
            strncmp(word, "$HOME/", 6) == 0 ||
            strncmp(word, "${HOME}", 7) == 0)) {
            analysis->outside = true;
        }
    }
    inspect_path(analysis, word, executable);
    if (analysis->outside) {
        analysis->outside_operand = operand;
    }
    free(fallback);
}

const char *const *policy_observer_names(void)
{
    return observer_enabled_names();
}

static bool protected_config_invalid;

static int load_protected_names(const char **patterns, size_t used)
{
    struct passwd *account = getpwuid(getuid());
    char path[4096];
    if (account == NULL
        || snprintf(path, sizeof(path), "%s/.config/ragent/protected-names", account->pw_dir)
            >= (int)sizeof(path)) {
        return -1;
    }
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
        return errno == ENOENT ? 0 : -1;
    }
    struct stat info;
    if (fstat(fd, &info) != 0 || !S_ISREG(info.st_mode) || info.st_uid != getuid()
        || (info.st_mode & 0022) != 0 || info.st_size > 8192) {
        close(fd);
        return -1;
    }
    FILE *file = fdopen(fd, "r");
    if (file == NULL) {
        close(fd);
        return -1;
    }
    char line[256];
    int status = 0;
    while (fgets(line, sizeof(line), file) != NULL) {
        size_t length = strlen(line);
        if (length == 0 || (line[length - 1] != '\n' && !feof(file))) {
            status = -1;
            break;
        }
        line[strcspn(line, "\r\n")] = '\0';
        if (line[0] == '\0' || line[0] == '#') {
            continue;
        }
        if (used >= 63 || strlen(line) > 128 || strchr(line, '/') != NULL) {
            status = -1;
            break;
        }
        for (const unsigned char *byte = (const unsigned char *)line; *byte != 0; ++byte) {
            if (*byte < 32 || *byte == 127) {
                status = -1;
            }
        }
        if (status != 0 || (patterns[used] = strdup(line)) == NULL) {
            status = -1;
            break;
        }
        ++used;
    }
    if (ferror(file)) {
        status = -1;
    }
    if (fclose(file) != 0) {
        status = -1;
    }
    return status;
}

const char *const *policy_protected_names(void)
{
    static const char *patterns[64] = {
        ".env*",
        "*.pem",
        "*.key",
        "id_rsa*",
        "id_ed25519*",
        ".netrc",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        ".ssh",
        ".aws",
        ".azure",
        ".gnupg",
        ".docker",
        ".config",
        ".local",
        "credentials",
        NULL,
    };
    static bool loaded;
    if (!loaded) {
        size_t used = 0;
        while (patterns[used] != NULL) {
            ++used;
        }
        protected_config_invalid = load_protected_names(patterns, used) != 0;
        loaded = true;
    }
    return patterns;
}

bool policy_protected_path(const char *text)
{
    const char *assignment = strchr(text, '=');
    if (assignment != NULL) {
        text = assignment + 1;
    }
    char *copy = strdup(text);
    if (copy == NULL) {
        return true;
    }
    const char *const *patterns = policy_protected_names();
    bool protected = false;
    char *context = NULL;
    for (char *part = strtok_r(copy, "/", &context); part != NULL && !protected;
         part = strtok_r(NULL, "/", &context)) {
        for (size_t index = 0; patterns[index] != NULL; ++index) {
            if (fnmatch(patterns[index], part, 0) == 0) {
                protected = true;
                break;
            }
        }
    }
    free(copy);
    return protected;
}

bool policy_tool_directory(const char *path)
{
    return (strncmp(path, "/usr/", 5) == 0 || strncmp(path, "/opt/", 5) == 0) &&
        path[5] != '\0' && strpbrk(path, "=\r\n\t") == NULL &&
        strstr(path, "/.") == NULL && strstr(path, "//") == NULL &&
        !policy_protected_path(path);
}

static bool safe_substitution(const char *script)
{
    if (script[0] != 's' || script[1] == '\0') {
        return false;
    }
    char separator = script[1];
    if (separator == '\\' || separator == '\n' || separator == '\r') {
        return false;
    }
    unsigned sections = 0;
    const char *cursor = script + 2;
    for (; *cursor != '\0' && sections < 2; ++cursor) {
        if (*cursor == '\\' && cursor[1] != '\0') {
            ++cursor;
        } else if (*cursor == separator) {
            ++sections;
        } else if (*cursor == '\n' || *cursor == '\r') {
            return false;
        }
    }
    if (sections != 2) {
        return false;
    }
    for (; *cursor != '\0'; ++cursor) {
        if (strchr("gIiMm0123456789", *cursor) == NULL) {
            return false;
        }
    }
    return true;
}

typedef enum {
    PROGRAM_OTHER,
    PROGRAM_WRITER,
    PROGRAM_NETWORK,
    PROGRAM_COMPILER
} ProgramCategory;

/* 仅用于解释提案风险；分类本身不授予执行权限。 */
static ProgramCategory program_category(const char *name)
{
    static const struct {
        const char *name;
        ProgramCategory category;
    } programs[] = {
        { "touch", PROGRAM_WRITER },
        { "mkdir", PROGRAM_WRITER },
        { "rm", PROGRAM_WRITER },
        { "rmdir", PROGRAM_WRITER },
        { "mv", PROGRAM_WRITER },
        { "cp", PROGRAM_WRITER },
        { "curl", PROGRAM_NETWORK },
        { "wget", PROGRAM_NETWORK },
        { "pip", PROGRAM_NETWORK },
        { "pip3", PROGRAM_NETWORK },
        { "npm", PROGRAM_NETWORK },
        { "npx", PROGRAM_NETWORK },
        { "ssh", PROGRAM_NETWORK },
        { "scp", PROGRAM_NETWORK },
        { "sftp", PROGRAM_NETWORK },
        { "gcc", PROGRAM_COMPILER },
        { "g++", PROGRAM_COMPILER },
        { "cc", PROGRAM_COMPILER },
        { "c++", PROGRAM_COMPILER },
        { "clang", PROGRAM_COMPILER },
        { "clang++", PROGRAM_COMPILER },
    };
    for (size_t index = 0; index < sizeof(programs) / sizeof(programs[0]); ++index) {
        if (strcmp(name, programs[index].name) == 0) {
            return programs[index].category;
        }
    }
    return PROGRAM_OTHER;
}

static bool find_executes(const char *argument)
{
    return strncmp(argument, "-exec", 5) == 0 || strncmp(argument, "-ok", 3) == 0;
}

static void inspect_command(TSNode node, Analysis *analysis)
{
    char *words[128] = { 0 };
    size_t count = 0;
    uint32_t children = ts_node_named_child_count(node);
    bool static_arguments = true;
    TSNode name = ts_node_child_by_field_name(node, "name", 4);
    char *executable = literal(name, analysis->source);
    const char *leaf = executable == NULL ? NULL : strrchr(executable, '/');
    leaf = leaf == NULL ? executable : leaf + 1;
    bool text_only = leaf != NULL &&
        (strcmp(leaf, "echo") == 0 || strcmp(leaf, "printf") == 0);
    for (uint32_t index = 0; index < children; ++index) {
        TSNode child = ts_node_named_child(node, index);
        if (type_is(child, "file_redirect") || type_is(child, "heredoc_redirect")) {
            continue;
        }
        bool command_name = type_is(child, "command_name");
        char *word = literal(child, analysis->source);
        if (command_name || !text_only) {
            inspect_path_node(child, analysis, command_name, word);
        }
        if (static_arguments && count < 128 && word != NULL) {
            words[count++] = word;
        } else {
            static_arguments = false;
            free(word);
        }
    }
    if (executable != NULL) {
        analysis->forbidden |= rules_named(RULE_FORBIDDEN, leaf);
        if (rules_named(RULE_DANGEROUS, leaf)) {
            analysis->confirmation = true;
            risk(analysis, 2, "规则要求逐次确认");
        }
        free(executable);
    }
    if (++analysis->commands > 32 || !static_arguments || count == 0) {
        analysis->confirmation = true;
        risk(analysis, 3, "包含动态命令、展开、赋值或尚未支持的参数语法");
        goto cleanup;
    }
    const char *program = system_program_name(words[0]);
    const char *const *observers = policy_observer_names();
    ProgramCategory category = program_category(program);
    if (category == PROGRAM_NETWORK) {
        risk(analysis, 3, "可能访问外部网络、引入第三方代码或改变外部系统");
    } else if (category == PROGRAM_WRITER) {
        risk(analysis, 2, "会修改挂载工作区；变更会反映到宿主机，不自动回滚");
    } else if (strcmp(program, "sed") == 0) {
        if (count >= 4 && strncmp(words[1], "-i", 2) == 0 && safe_substitution(words[2])) {
            risk(analysis, 2, "sed原地替换会修改工作区文件，不自动回滚");
        } else {
            risk(analysis, 3, "sed脚本可能写文件或执行命令，尚不能证明其完整行为");
        }
    } else if (strcmp(program, "git") == 0) {
        if (count < 2
            || (strcmp(words[1], "status") != 0 && strcmp(words[1], "log") != 0
                && strcmp(words[1], "diff") != 0)) {
            risk(analysis, 3, "Git操作可能变更仓库、调用外部程序或访问网络");
        } else {
            for (size_t index = 2; index < count; ++index) {
                const char *argument = words[index];
                if (strncmp(argument, "--", 2) == 0 && strcmp(argument, "--stat") != 0
                    && strcmp(argument, "--oneline") != 0 && strcmp(argument, "--short") != 0
                    && strcmp(argument, "--branch") != 0 && strcmp(argument, "--cached") != 0
                    && strcmp(argument, "--staged") != 0
                    && strncmp(argument, "--porcelain", 11) != 0 && strcmp(argument, "--") != 0) {
                    risk(analysis, 3, "Git参数不在已验证的观察选项内");
                }
                if (argument[0] == '-' && argument[1] != '-' && strcmp(argument, "-s") != 0
                    && strcmp(argument, "-b") != 0 && strncmp(argument, "-n", 2) != 0) {
                    risk(analysis, 3, "Git参数可能启用补丁、外部程序或其他动态行为");
                }
            }
        }

    } else if (category == PROGRAM_COMPILER) {
        const char *output = NULL;
        for (size_t index = 1; index + 1 < count; ++index) {
            if (strcmp(words[index], "-o") == 0) {
                output = words[index + 1];
                break;
            }
        }
        if (output != NULL) {
            risk_target(analysis, 3, "编译源码，可能生成或覆盖文件", output);
        } else {
            risk(analysis, 3, "编译源码，可能生成或覆盖文件并执行额外构建步骤");
        }
    } else if (strncmp(program, "./", 2) == 0) {
        risk_target(analysis, 3, "运行工作区程序，可能修改文件或访问网络", program);
    } else if (!in_list(program, observer_catalog())) {
        risk(analysis, 3, "解释器、项目代码或未知程序无法静态证明为只读");
    }
    if (in_list(program, observer_catalog()) && !in_list(program, observers)) {
        risk(analysis, 3, "该观察命令未在宿主机白名单启用，须在容器中执行");
    }
    if (strcmp(program, "find") == 0) {
        for (size_t index = 1; index < count; ++index) {
            const char *path = words[index];
            if (path[0] == '-' || strcmp(path, "(") == 0 || strcmp(path, "!") == 0) {
                break;
            }
            if (path[0] == '/' || strcmp(path, "..") == 0 ||
                strncmp(path, "../", 3) == 0 || strstr(path, "/..") != NULL) {
                risk(analysis, 3, "find 起点须为工作区内相对路径");
                break;
            }
        }
    }
    for (size_t index = 1; index < count; ++index) {
        if (policy_protected_path(words[index])) {
            risk(analysis, 3, "涉及受保护文件，在执行环境中不可访问");
        }
        if (strcmp(program, "find") == 0
            && (find_executes(words[index])
                || strcmp(words[index], "-delete") == 0 || strncmp(words[index], "-fprint", 7) == 0
                || strcmp(words[index], "-fprintf") == 0 || strcmp(words[index], "-fls") == 0)) {
            bool executes = find_executes(words[index]);
            risk(analysis, executes ? 3 : 2, "find包含删除、文件输出或执行其他程序的动作");
        }
        if (strcmp(program, "printf") == 0 && strcmp(words[index], "-v") == 0) {
            risk(analysis, 3, "包含Shell内建赋值参数");
        }
    }
    json_object *entry = json_object_new_object();
    json_object *arguments = json_object_new_array();
    for (size_t index = 0; index < count; ++index) {
        json_object_array_add(arguments, json_object_new_string(words[index]));
    }
    json_object_object_add(entry, "argv", arguments);
    json_object_object_add(entry, "start", json_object_new_int64(ts_node_start_byte(node)));
    json_object_object_add(entry, "end", json_object_new_int64(ts_node_end_byte(node)));
    json_object_array_add(analysis->programs, entry);
cleanup:
    for (size_t index = 0; index < count; ++index) {
        free(words[index]);
    }
}

static void inspect_node(TSNode node, Analysis *analysis, unsigned depth)
{
    if (depth > 128) {
        risk(analysis, 3, "语法嵌套超过分析上限");
        return;
    }
    const char *type = ts_node_type(node);
    if (strcmp(type, "command") == 0) {
        inspect_command(node, analysis);
    } else if (strcmp(type, "subshell") == 0) {
        analysis->confirmation = true;
        risk(analysis, 3, "子 Shell 需要逐次确认");
    } else if (strcmp(type, "heredoc_redirect") == 0) {
        bool quoted = false;
        uint32_t count = ts_node_named_child_count(node);
        for (uint32_t index = 0; index < count; ++index) {
            TSNode child = ts_node_named_child(node, index);
            if (type_is(child, "heredoc_start")) {
                size_t begin = ts_node_start_byte(child);
                size_t end = ts_node_end_byte(child);
                char quote = analysis->source[begin];
                quoted = end >= begin + 2 && (quote == '\'' || quote == '"') &&
                    analysis->source[end - 1] == quote;
            }
        }
        if (!quoted) {
            risk(analysis, 3, "未引用的heredoc可能包含Shell展开");
        } else if (analysis->level < 2) {
            risk(analysis, 2, "多行输入命令需确认后执行");
        }
        for (uint32_t index = 0; index < count; ++index) {
            TSNode child = ts_node_named_child(node, index);
            if (type_is(child, "heredoc_start") || type_is(child, "heredoc_end") ||
                (quoted && type_is(child, "heredoc_body"))) {
                continue;
            }
            inspect_node(child, analysis, depth + 1);
        }
        return;
    } else if (strcmp(type, "file_redirect") == 0) {
        TSNode destination = ts_node_child_by_field_name(node, "destination", 11);
        char *target = literal(destination, analysis->source);
        if (target == NULL || strcmp(target, "/dev/null") != 0) {
            inspect_path_node(destination, analysis, false, target);
        }
        const char *start = analysis->source + ts_node_start_byte(node);
        size_t length = ts_node_end_byte(node) - ts_node_start_byte(node);
        if (memchr(start, '>', length) != NULL) {
            if (target != NULL && !type_is(destination, "number")) {
                risk_target(analysis, 2, "写入文件，可能覆盖或追加内容", target);
            } else {
                risk(analysis, 2, "包含文件输出重定向，可能覆盖或追加工作区文件");
            }
        } else {
            risk(analysis, 3, "输入重定向须由容器解释，不能直接交给宿主机Shell");
        }
        free(target);
    } else if (strcmp(type, "program") != 0 && strcmp(type, "list") != 0
        && strcmp(type, "pipeline") != 0 && strcmp(type, "subshell") != 0
        && strcmp(type, "redirected_statement") != 0 && strcmp(type, "comment") != 0
        && strcmp(type, "word") != 0 && strcmp(type, "number") != 0
        && strcmp(type, "command_name") != 0 && strcmp(type, "string") != 0
        && strcmp(type, "raw_string") != 0 && strcmp(type, "string_content") != 0) {
        risk(analysis, 3, "包含解释器展开、控制结构或无法静态确定的语法");
    }
    uint32_t children = ts_node_named_child_count(node);
    for (uint32_t index = 0; index < children; ++index) {
        inspect_node(ts_node_named_child(node, index), analysis, depth + 1);
    }
    uint32_t tokens = ts_node_child_count(node);
    for (uint32_t index = 0; index < tokens; ++index) {
        TSNode child = ts_node_child(node, index);
        if (!ts_node_is_named(child) && type_is(child, "&")) {
            risk(analysis, 3, "后台执行无法按普通观察命令同步管理");
        }
    }
}

static bool static_command(TSNode node, const char *source, size_t words)
{
    if (ts_node_named_child_count(node) != words) {
        return false;
    }
    for (size_t i = 0; i < words; ++i) {
        TSNode word = ts_node_named_child(node, (uint32_t)i);
        if (type_is(word, "command_name")) {
            word = ts_node_named_child(word, 0);
        }
        if (type_is(word, "word")) {
            size_t end = ts_node_end_byte(word);
            for (size_t offset = ts_node_start_byte(word); offset < end; ++offset) {
                if (strchr("*?[", source[offset]) != NULL) {
                    return false;
                }
            }
        }
    }
    return true;
}

static bool direct_allowed(json_object *argv)
{
    const char *program = json_object_get_string(json_object_array_get_idx(argv, 0));
    const char *const dynamic[] = {
        "sh", "bash", "dash", "zsh", "fish", "ksh", "env", "eval", "exec", "command",
        "busybox", "xargs", "perl", "ruby", "node", "awk", "sed", NULL,
    };
    if (in_list(program, dynamic) || strncmp(program, "python", 6) == 0) {
        return false;
    }
    size_t count = json_object_array_length(argv);
    bool compiler = strcmp(program, "gcc") == 0;
    bool output = false;
    bool output_next = false;
    for (size_t i = 1; i < count; ++i) {
        const char *word = json_object_get_string(json_object_array_get_idx(argv, i));
        if (policy_protected_path(word)) {
            return false;
        }
        if (strcmp(program, "find") == 0 &&
            (strcmp(word, "/") == 0 || word[0] == '/' || strstr(word, "..") ||
             find_executes(word) ||
             strcmp(word, "-delete") == 0 || strncmp(word, "-f", 2) == 0)) {
            return false;
        }
        if (!compiler) {
            continue;
        }
        if (output_next) {
            if (!*word || word[0] == '-' || word[0] == '/' || strstr(word, "..") ||
                strspn(word, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./-")
                    != strlen(word)) {
                return false;
            }
            output = true;
            output_next = false;
        } else if (strcmp(word, "-o") == 0 && !output) {
            output_next = true;
        } else if (strcmp(word, "-Wall") != 0 && strcmp(word, "-Wextra") != 0 &&
                   strcmp(word, "-O2") != 0 &&
                   (word[0] == '-' || word[0] == '@' || word[0] == '/' || strstr(word, ".."))) {
            return false;
        }
    }
    return !compiler || (output && !output_next);
}

json_object *analyze_command_policy(const char *command, int workspace, const char *root,
    const char *cwd, TSTree **readonly_tree)
{
    Analysis analysis = {
        .source = command,
        .workspace = workspace,
        .root = root,
        .cwd = cwd,
        .level = 1,
        .risks = json_object_new_array(),
        .programs = json_object_new_array(),
    };
    TSParser *parser = ts_parser_new();
    TSTree *tree = NULL;
    const char *denial = NULL;
    json_object *direct = NULL;
    json_object *static_argv = NULL;
    bool external_read = false;
    size_t length = strlen(command);
    policy_protected_names();
    if (!observer_whitelist_current()->valid) {
        denial = observer_whitelist_current()->error;
    } else if (protected_config_invalid) {
        denial = "本机敏感文件配置非法，未执行；请检查~/.config/ragent/protected-names";
    } else if (length == 0 || length > POLICY_COMMAND_LIMIT) {
        denial = "命令为空或超过16 KiB限制";
    } else if (parser == NULL || !ts_parser_set_language(parser, tree_sitter_bash())) {
        denial = "命令语法分析器不可用";
    } else {
        tree = ts_parser_parse_string(parser, NULL, command, (uint32_t)length);
        if (tree == NULL || ts_node_has_error(ts_tree_root_node(tree))) {
            denial = "命令存在语法错误，未执行";
        } else {
            inspect_node(ts_tree_root_node(tree), &analysis, 0);
            TSNode root = ts_tree_root_node(tree);
            if (analysis.commands == 1 && json_object_array_length(analysis.programs) == 1 &&
                ts_node_child_count(root) == 1 &&
                type_is(ts_node_named_child(root, 0), "command")) {
                TSNode node = ts_node_named_child(root, 0);
                json_object *entry = json_object_array_get_idx(analysis.programs, 0);
                json_object *argv = json_object_object_get(entry, "argv");
                if (static_command(node, command, json_object_array_length(argv))) {
                    static_argv = argv;
                    if (analysis.outside && !analysis.forbidden && !analysis.confirmation &&
                        analysis.level == 1 && json_object_array_length(argv) == 2) {
                        const char *program = json_object_get_string(
                            json_object_array_get_idx(argv, 0));
                        const char *path = json_object_get_string(
                            json_object_array_get_idx(argv, 1));
                        external_read = path[0] == '/' &&
                            (strcmp(program, "ls") == 0 || strcmp(program, "cat") == 0);
                    }
                    if (!analysis.forbidden && !analysis.confirmation && rules_exact(argv) &&
                        direct_allowed(argv) && analysis.level != 1) {
                        direct = argv;
                    }
                }
            }
            if (analysis.forbidden) {
                denial = "命令被 rules.yaml 禁止";
            } else if (analysis.outside) {
                denial = "操作数超出授权工作区，未执行";
            } else if (analysis.commands == 0) {
                denial = "命令不包含可执行步骤";
            }
        }
    }
    if (denial != NULL) {
        risk(&analysis, 3, denial);
    }
    json_object *result = json_object_new_object();
    json_object_object_add(result, "level", json_object_new_int(analysis.level));
    bool host_readonly = denial == NULL && analysis.level == 1;
    json_object_object_add(result, "host_readonly_allowed", json_object_new_boolean(host_readonly));
    json_object_object_add(result,
        "environment",
        json_object_new_string(analysis.level == 1 ? "host_readonly" : "container"));
    if (external_read) {
        json_object_object_add(result, "external_read", json_object_new_boolean(true));
    }
    if (static_argv != NULL) {
        json_object_object_add(result, "static_argv", json_object_get(static_argv));
    }
    if (direct != NULL) {
        risk(&analysis, 2, "已授权的精确调用，在无网络容器中执行，可写入工作区");
        json_object_object_add(result, "direct_argv", json_object_get(direct));
    }
    json_object_object_add(result, "force_confirmation",
        json_object_new_boolean(analysis.confirmation));
    json_object_object_add(result, "risks", analysis.risks);
    json_object_object_add(result, "programs", analysis.programs);
    json_object_object_add(
        result, "denial_reason", denial == NULL ? NULL : json_object_new_string(denial));
    if (!analysis.forbidden && !ts_node_is_null(analysis.outside_operand)) {
        uint32_t start = ts_node_start_byte(analysis.outside_operand);
        uint32_t end = ts_node_end_byte(analysis.outside_operand);
        json_object_object_add(result, "denial_operand",
            json_object_new_string_len(command + start, (int)(end - start)));
    }
    if (readonly_tree != NULL) {
        *readonly_tree = NULL;
        if (host_readonly) {
            *readonly_tree = tree;
            tree = NULL;
        }
    }
    ts_tree_delete(tree);
    ts_parser_delete(parser);
    return result;
}

json_object *command_workspace_policy(const char *command, int workspace, const char *root,
    const char *cwd)
{
    return analyze_command_policy(command, workspace, root, cwd, NULL);
}

json_object *command_policy(const char *command)
{
    return command_workspace_policy(command, -1, NULL, NULL);
}
