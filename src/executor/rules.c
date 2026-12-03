#include "executor/rules.h"

#include <stdio.h>
#include <string.h>
#include <yaml.h>

const char *const rule_groups[RULE_GROUPS] = {
    "safe_commands",
    "conditional_commands",
    "dangerous_commands",
    "forbidden_commands",
};

static json_object *node(yaml_parser_t *parser, yaml_event_t *event, unsigned depth)
{
    if (depth > 4) {
        return NULL;
    }
    if (event->type == YAML_SCALAR_EVENT) {
        yaml_char_t *value = event->data.scalar.value;
        size_t length = event->data.scalar.length;
        if (event->data.scalar.anchor || event->data.scalar.tag ||
            memchr(value, 0, length)) {
            return NULL;
        }
        return json_object_new_string_len((const char *)value, (int)length);
    }
    bool mapping = event->type == YAML_MAPPING_START_EVENT;
    if (mapping ? event->data.mapping_start.anchor || event->data.mapping_start.tag
                : event->type != YAML_SEQUENCE_START_EVENT ||
                  event->data.sequence_start.anchor || event->data.sequence_start.tag) {
        return NULL;
    }
    json_object *value = mapping ? json_object_new_object() : json_object_new_array();
    for (;;) {
        yaml_event_t child;
        if (!yaml_parser_parse(parser, &child)) {
            break;
        }
        if (child.type == (mapping ? YAML_MAPPING_END_EVENT : YAML_SEQUENCE_END_EVENT)) {
            yaml_event_delete(&child);
            return value;
        }
        json_object *item = node(parser, &child, depth + 1);
        yaml_event_delete(&child);
        if (item == NULL) {
            break;
        }
        if (!mapping) {
            json_object_array_add(value, item);
            continue;
        }
        const char *key = json_object_get_string(item);
        if (!json_object_is_type(item, json_type_string) ||
            json_object_object_get(value, key) || !yaml_parser_parse(parser, &child)) {
            json_object_put(item);
            break;
        }
        json_object *field = node(parser, &child, depth + 1);
        yaml_event_delete(&child);
        if (field != NULL) {
            json_object_object_add(value, key, field);
        }
        json_object_put(item);
        if (field == NULL) {
            break;
        }
    }
    json_object_put(value);
    return NULL;
}

json_object *rules_parse(const char *text, size_t length, char *error, size_t capacity)
{
    yaml_parser_t parser;
    if (!yaml_parser_initialize(&parser)) {
        snprintf(error, capacity, "无法初始化 YAML 解析器");
        return NULL;
    }
    yaml_parser_set_input_string(&parser, (const unsigned char *)text, length);
    yaml_event_type_t expected[] = {
        YAML_STREAM_START_EVENT,
        YAML_DOCUMENT_START_EVENT,
        YAML_MAPPING_START_EVENT,
        YAML_DOCUMENT_END_EVENT,
        YAML_STREAM_END_EVENT,
    };
    json_object *result = NULL;
    for (size_t i = 0; i < sizeof(expected) / sizeof(expected[0]); ++i) {
        yaml_event_t event;
        if (!yaml_parser_parse(&parser, &event)) {
            goto invalid;
        }
        bool match = event.type == expected[i];
        if (match && event.type == YAML_MAPPING_START_EVENT) {
            result = node(&parser, &event, 0);
            match = result != NULL;
        }
        yaml_event_delete(&event);
        if (!match) {
            goto invalid;
        }
    }
    yaml_parser_delete(&parser);
    return result;
invalid:
    snprintf(error, capacity, "rules.yaml 第 %zu 行附近的 YAML 结构非法",
        parser.mark.line + 1);
    yaml_parser_delete(&parser);
    json_object_put(result);
    return NULL;
}

static bool name_valid(const char *name)
{
    const char *allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.+-";
    return name && name[0] && name[0] != '-' && name[0] != '.' && strlen(name) <= 64 &&
        strspn(name, allowed) == strlen(name);
}

static const char *entry_name(json_object *entry)
{
    if (json_object_is_type(entry, json_type_array)) {
        entry = json_object_array_get_idx(entry, 0);
    }
    return json_object_is_type(entry, json_type_string) ? json_object_get_string(entry) : NULL;
}

static bool name_in(json_object *list, const char *name, bool family)
{
    for (size_t i = 0; json_object_is_type(list, json_type_array) &&
         i < json_object_array_length(list); ++i) {
        const char *value = entry_name(json_object_array_get_idx(list, i));
        if (value && (strcmp(value, name) == 0 ||
            (family && strcmp(value, "mkfs") == 0 && strncmp(name, "mkfs.", 5) == 0))) {
            return true;
        }
    }
    return false;
}

bool rules_validate(json_object *rules, unsigned *enabled)
{
    *enabled = 0;
    if (!json_object_is_type(rules, json_type_object) ||
        json_object_object_length(rules) > RULE_GROUPS) {
        return false;
    }
    size_t groups = 0;
    for (unsigned group = 0; group < RULE_GROUPS; ++group) {
        json_object *list = json_object_object_get(rules, rule_groups[group]);
        if (list == NULL) {
            continue;
        }
        ++groups;
        if (!json_object_is_type(list, json_type_array) || json_object_array_length(list) > 128) {
            return false;
        }
        for (size_t i = 0; json_object_is_type(list, json_type_array) &&
         i < json_object_array_length(list); ++i) {
            json_object *entry = json_object_array_get_idx(list, i);
            const char *name = entry_name(entry);
            if (!name_valid(name)) {
                return false;
            }
            if (json_object_is_type(entry, json_type_array)) {
                if (group > RULE_CONDITIONAL || json_object_array_length(entry) > 33) {
                    return false;
                }
                for (size_t j = 0; j < json_object_array_length(entry); ++j) {
                    json_object *word = json_object_array_get_idx(entry, j);
                    if (!json_object_is_type(word, json_type_string) ||
                        json_object_get_string_len(word) > 512 ||
                        strlen(json_object_get_string(word)) !=
                            (size_t)json_object_get_string_len(word)) {
                        return false;
                    }
                }
            } else if (group == RULE_SAFE) {
                int index = observer_name_index(name);
                if (index >= 0) {
                    *enabled |= 1U << index;
                }
            }
            if (group <= RULE_CONDITIONAL &&
                (name_in(json_object_object_get(rules, rule_groups[RULE_FORBIDDEN]), name, true) ||
                 name_in(json_object_object_get(rules, rule_groups[RULE_DANGEROUS]), name, false))) {
                return false;
            }
        }
    }
    return groups == (size_t)json_object_object_length(rules);
}

json_object *rules_defaults(unsigned enabled)
{
    json_object *rules = json_object_new_object();
    for (unsigned group = 0; group < RULE_GROUPS; ++group) {
        json_object_object_add(rules, rule_groups[group], json_object_new_array());
    }
    json_object *safe = json_object_object_get(rules, rule_groups[RULE_SAFE]);
    for (unsigned i = 0; i < OBSERVER_COUNT; ++i) {
        if (enabled & (1U << i)) {
            json_object_array_add(safe, json_object_new_string(observer_catalog()[i]));
        }
    }
    const char *dangerous[] = {"rm", "mv", "cp", "chmod", NULL};
    const char *forbidden[] = {
        "sudo", "su", "apt", "yum", "systemctl", "dd", "mkfs", "shutdown", "reboot", NULL,
    };
    for (unsigned group = RULE_DANGEROUS; group <= RULE_FORBIDDEN; ++group) {
        const char **names = group == RULE_DANGEROUS ? dangerous : forbidden;
        json_object *list = json_object_object_get(rules, rule_groups[group]);
        for (size_t i = 0; names[i]; ++i) {
            json_object_array_add(list, json_object_new_string(names[i]));
        }
    }
    return rules;
}

bool rules_named(enum RuleGroup group, const char *program)
{
    json_object *list = json_object_object_get(rules_current(), rule_groups[group]);
    return name_in(list, program, group == RULE_FORBIDDEN);
}

bool rules_exact(json_object *argv)
{
    const char *name = entry_name(argv);
    if (!name_valid(name)) {
        return false;
    }
    for (unsigned group = RULE_SAFE; group <= RULE_CONDITIONAL; ++group) {
        json_object *list = json_object_object_get(rules_current(), rule_groups[group]);
        for (size_t i = 0; json_object_is_type(list, json_type_array) &&
         i < json_object_array_length(list); ++i) {
            json_object *entry = json_object_array_get_idx(list, i);
            if (json_object_equal(entry, argv) ||
                (group == RULE_SAFE && json_object_array_length(argv) == 1 &&
                 json_object_equal(entry, json_object_array_get_idx(argv, 0)))) {
                return true;
            }
        }
    }
    return false;
}
