/*
 * The main program of "Photo Downselector.app". make_app.sh compiles it with:
 *
 *   -DPYTHON="/usr/bin/python3"   the interpreter to run
 *   -DSCRIPT="gui.py"             the file in Contents/Resources to run
 *   -DAPP_NAME="Photo Downselector"   for the failure dialog
 *   -DLOG_NAME="photo_downselector.log"
 *
 * Why this is C and not the shell script Beat Thief uses: macOS decides whether
 * an app may read ~/Desktop by looking at which program is doing the reading.
 * When the bundle's executable is a shell script, that program is /bin/bash and
 * then python3, never the app, so a "Photo Downselector wants to access your
 * Desktop" permission can neither be asked for nor kept. Here the executable is
 * this compiled program, and it starts python as a child and waits - it does not
 * exec() into python, which would swap the program's identity for python's. The
 * child's file access is then charged to the app, the prompt names the app, and
 * the answer sticks.
 *
 * Everything python prints goes to the log. If python exits with an error a
 * dialog says so and shows the last line of the log: a launcher that does
 * nothing when double-clicked is the worst outcome.
 */

#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

/* The last non-empty line of the log, with quotes and backslashes removed so it
 * can sit inside an AppleScript string. */
static void last_line(const char *path, char *out, size_t size)
{
    out[0] = '\0';
    FILE *f = fopen(path, "r");
    if (!f)
        return;
    char line[512];
    while (fgets(line, sizeof line, f)) {
        if (line[strspn(line, " \t\r\n")] != '\0')
            snprintf(out, size, "%s", line);
    }
    fclose(f);
    size_t j = 0;
    for (size_t i = 0; out[i]; i++) {
        if (out[i] == '"' || out[i] == '\\' || out[i] == '\n' || out[i] == '\r')
            continue;
        out[j++] = out[i];
    }
    out[j] = '\0';
}

static void tell_the_user(const char *log_path)
{
    char detail[512];
    last_line(log_path, detail, sizeof detail);

    char script[2048];
    snprintf(script, sizeof script,
             "display dialog \"%s could not start.\n\n%s\n\nFull log: %s\" "
             "with title \"%s\" buttons {\"OK\"} default button 1 with icon caution",
             APP_NAME, detail, log_path, APP_NAME);

    char *argv[] = {"/usr/bin/osascript", "-e", script, NULL};
    pid_t pid;
    if (posix_spawn(&pid, argv[0], NULL, NULL, argv, environ) == 0)
        waitpid(pid, NULL, 0);
}

int main(void)
{
    const char *home = getenv("HOME");
    if (!home)
        home = "";

    char log_dir[PATH_MAX], log_path[PATH_MAX];
    snprintf(log_dir, sizeof log_dir, "%s/Library/Logs", home);
    snprintf(log_path, sizeof log_path, "%s/%s", log_dir, LOG_NAME);
    mkdir(log_dir, 0755);

    /* .../Contents/MacOS/<exe>  ->  .../Contents/Resources */
    char exe[PATH_MAX], real[PATH_MAX];
    uint32_t n = sizeof exe;
    if (_NSGetExecutablePath(exe, &n) != 0 || !realpath(exe, real)) {
        fprintf(stderr, "cannot find myself\n");
        return 1;
    }
    char *slash = strrchr(real, '/');
    if (!slash)
        return 1;
    *slash = '\0';
    char resources[PATH_MAX];
    snprintf(resources, sizeof resources, "%s/../Resources", real);
    if (chdir(resources) != 0) {
        tell_the_user(log_path);
        return 1;
    }

    int log_fd = open(log_path, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (log_fd >= 0) {
        dprintf(log_fd, "--- launched ---\n");
    }

    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    if (log_fd >= 0) {
        posix_spawn_file_actions_adddup2(&actions, log_fd, 1);
        posix_spawn_file_actions_adddup2(&actions, log_fd, 2);
    }

    /* arch pins the architecture: /usr/bin/python3 is universal, and started
     * from an app bundle macOS may pick the x86_64 slice, which cannot load
     * this machine's arm64 libraries. -u so a crash does not lose the log. */
    char *argv[] = {"/usr/bin/arch", "-" ARCH, PYTHON, "-u", SCRIPT, NULL};
    pid_t pid;
    int rc = posix_spawn(&pid, argv[0], &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    if (rc != 0) {
        if (log_fd >= 0)
            dprintf(log_fd, "could not start python: error %d\n", rc);
        tell_the_user(log_path);
        return 1;
    }
    if (log_fd >= 0)
        close(log_fd);

    int status = 0;
    waitpid(pid, &status, 0);
    int code = WIFEXITED(status) ? WEXITSTATUS(status) : 1;
    if (code != 0)
        tell_the_user(log_path);
    return code;
}
