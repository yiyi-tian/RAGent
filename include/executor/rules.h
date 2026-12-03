#ifndef RAGENT_EXECUTOR_RULES_H
#define RAGENT_EXECUTOR_RULES_H
#include "executor/whitelist.h"

enum RuleGroup {
    RULE_SAFE,
    RULE_CONDITIONAL,
    RULE_DANGEROUS,
    RULE_FORBIDDEN,
    RULE_GROUPS
};

extern const char *const rule_groups[RULE_GROUPS];
json_object *rules_parse(const char *text, size_t length, char *error, size_t capacity);
json_object *rules_defaults(unsigned enabled);
bool rules_validate(json_object *rules, unsigned *enabled);
const json_object *rules_current(void);
bool rules_named(enum RuleGroup group, const char *program);
bool rules_exact(json_object *argv);
/* 目录描述符由调用者持有，写入前比较确认时的快照。 */
int rules_load_at(int directory, ObserverWhitelist *state);
int rules_save_at(int directory, const ObserverWhitelist *expected, json_object *rules,
                  bool reset, char *error, size_t capacity);
int rules_save(const ObserverWhitelist *expected, json_object *rules, bool reset,
               char *error, size_t capacity);

#endif
