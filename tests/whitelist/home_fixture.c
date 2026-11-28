#define _GNU_SOURCE
#include <pwd.h>
#include <stdlib.h>
#include <sys/types.h>
#include <unistd.h>

/* 只供测试子进程使用，避免测试客户端写入真实用户的配置。此库不安装。 */
struct passwd *getpwuid(uid_t uid)
{
    static struct passwd account;
    char *directory = getenv("RAGENT_TEST_HOME");
    if (directory == NULL || uid != getuid()) {
        return NULL;
    }
    account.pw_name = "ragent-fixture";
    account.pw_passwd = "x";
    account.pw_uid = getuid();
    account.pw_gid = getgid();
    account.pw_gecos = "RAGent test";
    account.pw_dir = directory;
    account.pw_shell = "/bin/bash";
    return &account;
}
