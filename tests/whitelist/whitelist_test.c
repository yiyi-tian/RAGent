#define _GNU_SOURCE
#include "executor/rules.h"
#include "protocol/protocol.h"

#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static void write_config(int directory, const char *text)
{
    int fd = openat(directory, "rules.yaml", O_WRONLY | O_CREAT | O_TRUNC, 0600);
    assert(fd >= 0);
    size_t length = strlen(text);
    assert(write(fd, text, length) == (ssize_t)length);
    assert(close(fd) == 0);
}

static int save_mask(int directory, const ObserverWhitelist *state, unsigned enabled,
    bool reset, char *error, size_t capacity)
{
    json_object *rules = rules_defaults(enabled);
    int status = rules_save_at(directory, state, rules, reset, error, capacity);
    json_object_put(rules);
    return status;
}

int main(void)
{
    char temporary[] = "/tmp/ragent-whitelist-unit-XXXXXX";
    assert(mkdtemp(temporary) != NULL);
    int directory = open(temporary, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    assert(directory >= 0);
    ObserverWhitelist state;
    char error[256];
    assert(rules_load_at(directory, &state) == 0);
    assert(state.missing && state.enabled == OBSERVER_DEFAULT_MASK);
    assert(save_mask(directory, &state, 0, false, error, sizeof(error)) == 0);
    assert(rules_load_at(directory, &state) == 0);
    assert(!state.missing && state.enabled == 0);
    write_config(directory, "# 观察命令\nsafe_commands: [ls, ls, git]\n");
    assert(rules_load_at(directory, &state) == 0);
    unsigned expected = (1U << observer_name_index("ls")) | (1U << observer_name_index("git"));
    assert(state.enabled == expected);
    ObserverWhitelist before = state;
    write_config(directory, "safe_commands: [pwd]\n");
    assert(save_mask(directory, &before, 0, false, error, sizeof(error)) < 0);
    assert(rules_load_at(directory, &state) == 0 && state.enabled != 0);
    const char *bad[] = {
        "unknown: [pwd]\n",
        "safe_commands: [ls]\nsafe_commands: [pwd]\n",
        "safe_commands: &a [ls]\nconditional_commands: *a\n",
        "safe_commands: [/usr/bin/ls]\n",
        "safe_commands: [ls -a]\n",
        "ls; echo bad\n",
        "*\n",
    };
    for (unsigned index = 0; index < sizeof(bad) / sizeof(bad[0]); ++index) {
        write_config(directory, bad[index]);
        assert(rules_load_at(directory, &state) < 0 && !state.valid);
        assert(save_mask(directory, &state, 1, false, error, sizeof(error)) < 0);
    }
    assert(save_mask(directory, &state, OBSERVER_DEFAULT_MASK, true,
        error, sizeof(error)) == 0);
    assert(rules_load_at(directory, &state) == 0);
    const char *requests[] = {
        "{\"action\":\"update\",\"add\":[\"python3\"]}",
        "{\"action\":\"update\",\"add\":[\"ls\"],\"remove\":[\"ls\"]}",
        "{\"action\":\"reset\",\"approved\":true}",
        "{\"action\":\"show\",\"path\":\"/tmp/other\"}",
    };
    for (unsigned index = 0; index < sizeof(requests) / sizeof(requests[0]); ++index) {
        json_object *request = json_parse_object((const unsigned char *)requests[index],
            strlen(requests[index]));
        unsigned enabled;
        bool reset;
        bool show;
        assert(observer_whitelist_prepare(request, &state, &enabled, &reset, &show,
            error, sizeof(error)) < 0);
        json_object_put(request);
    }
    char oversized[9001];
    memset(oversized, 'x', sizeof(oversized) - 1);
    oversized[sizeof(oversized) - 1] = '\0';
    write_config(directory, oversized);
    assert(rules_load_at(directory, &state) < 0);
    assert(save_mask(directory, &state, OBSERVER_DEFAULT_MASK, true,
        error, sizeof(error)) == 0);
    assert(rules_load_at(directory, &state) == 0);
    assert(state.enabled == OBSERVER_DEFAULT_MASK);
    assert(fchmodat(directory, "rules.yaml", 0666, 0) == 0);
    assert(rules_load_at(directory, &state) < 0);
    assert(save_mask(directory, &state, 1, true, error, sizeof(error)) < 0);
    assert(unlinkat(directory, "rules.yaml", 0) == 0);
    assert(symlinkat("/etc/passwd", directory, "rules.yaml") == 0);
    assert(rules_load_at(directory, &state) < 0);
    assert(save_mask(directory, &state, 1, true, error, sizeof(error)) < 0);
    assert(unlinkat(directory, "rules.yaml", 0) == 0);
    write_config(directory, "safe_commands: [ls]\n");
    assert(rules_load_at(directory, &state) == 0);
    int lock = openat(directory, "rules.yaml.lock", O_RDWR | O_CLOEXEC);
    assert(lock >= 0 && flock(lock, LOCK_EX | LOCK_NB) == 0);
    assert(save_mask(directory, &state, 0, false, error, sizeof(error)) < 0);
    close(lock);
    assert(unlinkat(directory, "rules.yaml", 0) == 0);
    assert(unlinkat(directory, "rules.yaml.lock", 0) == 0);
    close(directory);
    assert(rmdir(temporary) == 0);
    return 0;
}
