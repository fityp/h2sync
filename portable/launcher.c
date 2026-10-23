/* H2Sync.app's executable: runs app/launch.sh from the portable folder.
 *
 * macOS only asks for access to a removable volume on behalf of an app whose
 * executable is a real program; with a shell script as the executable, reading
 * the card fails with "Operation not permitted" and no prompt. exec keeps this
 * process, so /bin/sh and Python run as H2Sync.app and share its permission. */
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    char exe[PATH_MAX], real[PATH_MAX], script[PATH_MAX + 32], log[PATH_MAX];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0 || !realpath(exe, real))
        return 1;
    /* .../H2Sync/H2Sync.app/Contents/MacOS/H2Sync -> .../H2Sync */
    for (int i = 0; i < 4; i++) {
        char *slash = strrchr(real, '/');
        if (!slash || slash == real)
            return 1;
        *slash = '\0';
    }
    snprintf(script, sizeof script, "%s/app/launch.sh", real);

    const char *tmp = getenv("TMPDIR");
    snprintf(log, sizeof log, "%s/h2sync.log", tmp && *tmp ? tmp : "/tmp");
    int fd = open(log, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd >= 0) {
        dup2(fd, STDOUT_FILENO);
        dup2(fd, STDERR_FILENO);
        close(fd);
    }

    char **args = calloc(argc + 2, sizeof *args);
    args[0] = "/bin/sh";
    args[1] = script;
    for (int i = 1; i < argc; i++)
        args[i + 1] = argv[i];
    execv("/bin/sh", args);
    perror("H2Sync: /bin/sh");
    return 1;
}
