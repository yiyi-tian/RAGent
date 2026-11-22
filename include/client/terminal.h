#ifndef RAGENT_CLIENT_TERMINAL_H
#define RAGENT_CLIENT_TERMINAL_H
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

/* 将控制字符、无效UTF-8及双向控制字符转为可见转义，不截断正文。调用者free返回值。 */
char *terminal_text(const unsigned char *data, size_t length);
/* 按整秒显示耗时，省略前导零单位；output至少32字节。 */
void terminal_format_duration(int64_t milliseconds, char output[32]);

/* 命令使用独立高亮，非TTY、NO_COLOR或TERM=dumb时输出纯文本。 */
int terminal_command_write(FILE *output, const unsigned char *data, size_t length);
int terminal_write(FILE *output, const unsigned char *data, size_t length);
#endif
