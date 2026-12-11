#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    if (argc != 2) {
        return 2;
    }
    /* 固定业务环境，仅保留容器中显式设置的代理；不继承其他凭证。 */
    char *environment[12] = {
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "HOME=/tmp",
        "LC_ALL=C.UTF-8",
        "GIT_TERMINAL_PROMPT=0",
        "PIP_USER=1",
        "PIP_BREAK_SYSTEM_PACKAGES=1",
        NULL,
    };
    const char *proxy_names[] = {
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
    };
    size_t count = 0;
    while (environment[count] != NULL) {
        ++count;
    }
    for (size_t index = 0; index < 4; ++index) {
        size_t length = strlen(proxy_names[index]);
        for (char **entry = environ; *entry != NULL; ++entry) {
            if (strncmp(*entry, proxy_names[index], length) == 0 && (*entry)[length] == '=') {
                environment[count++] = *entry;
                break;
            }
        }
    }
    for (char **entry = environ; *entry != NULL; ++entry) {
        if (strncmp(*entry, "PYTHONUSERBASE=", 15) == 0) {
            environment[count++] = *entry;
            break;
        }
    }
    environment[count] = NULL;
    char *command[] = {
        "bash",
        "--noprofile",
        "--norc",
        "-c",
        argv[1],
        NULL,
    };
    execve("/bin/bash", command, environment);
    perror("执行已确认命令失败");
    return 127;
}
