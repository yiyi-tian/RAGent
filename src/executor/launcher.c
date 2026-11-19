#define _GNU_SOURCE
#include <stdio.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    if (argc != 2) {
        return 2;
    }
    /* 固定环境，不继承Docker客户端或宿主机凭证；用户安装的依赖保留在工作区。 */
    char *environment[] = {
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "HOME=/root",
        "LC_ALL=C.UTF-8",
        "GIT_TERMINAL_PROMPT=0",
        "PIP_USER=1",
        "PIP_BREAK_SYSTEM_PACKAGES=1",
        "PYTHONUSERBASE=/workspace/.ragent-packages/python",
        NULL,
    };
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
