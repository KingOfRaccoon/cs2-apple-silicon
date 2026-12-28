#include <CoreAudio/CoreAudio.h>
#include <CoreFoundation/CoreFoundation.h>
#include <fcntl.h>
#include <libproc.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/file.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

// Full 1 MB buffer matching macOS KERN_ARGMAX (1048576) so Wine/Steam processes
// with large environment blocks never fail sysctl(KERN_PROCARGS2) with ENOMEM.
#define PROCARGS_MAX_BUF (1024 * 1024)
#define MAX_CRITICAL_PROCS 128
#define MAX_TEMP_PINNED 2048
#define MAX_BOOSTED_TRACK 128

enum {
    PROC_OTHER = 0,
    PROC_CS2 = 1,
    PROC_WINE_CRITICAL = 2,
    PROC_WINE_AUDIO = 3,
    PROC_WINE_DISCARDABLE = 4,
    PROC_MACOS_TEMP_BG = 5
};

typedef struct {
    pid_t pid;
    uint64_t start_sec;
    uint64_t start_usec;
} tracked_proc_t;

static char g_argbuf[PROCARGS_MAX_BUF];
static atomic_bool g_cs2_running = false;
static atomic_bool g_steam_running = false;
static atomic_bool g_audio_guard_dirty = false;
static volatile sig_atomic_t g_prep_requested = 0;
static volatile sig_atomic_t g_should_exit = 0;
static time_t g_prep_until = 0;

static tracked_proc_t g_temp_pinned[MAX_TEMP_PINNED];
static size_t g_temp_pinned_count = 0;

static tracked_proc_t g_boosted_pids[MAX_BOOSTED_TRACK];
static size_t g_boosted_pids_count = 0;

static bool contains_ci(const char *haystack, size_t hlen, const char *needle_lower) {
    size_t nlen = strlen(needle_lower);
    if (hlen < nlen) return false;
    for (size_t i = 0; i + nlen <= hlen; ++i) {
        size_t j = 0;
        for (; j < nlen; ++j) {
            char c = haystack[i + j];
            if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a');
            if (c != needle_lower[j]) break;
        }
        if (j == nlen) return true;
    }
    return false;
}

static bool get_proc_starttime(pid_t pid, uint64_t *sec, uint64_t *usec) {
    if (pid <= 1) return false;
    struct proc_bsdinfo binfo;
    if (proc_pidinfo((int)pid, PROC_PIDTBSDINFO, 0, &binfo, (int)sizeof(binfo)) != (int)sizeof(binfo)) {
        return false;
    }
    *sec = binfo.pbi_start_tvsec;
    *usec = binfo.pbi_start_tvusec;
    return true;
}

static bool tracked_contains(const tracked_proc_t *arr, size_t n, pid_t pid, uint64_t sec, uint64_t usec) {
    for (size_t i = 0; i < n; ++i) {
        if (arr[i].pid == pid && arr[i].start_sec == sec && arr[i].start_usec == usec) {
            return true;
        }
    }
    return false;
}

static void prune_dead_temp_pinned(void) {
    size_t w = 0;
    for (size_t i = 0; i < g_temp_pinned_count; ++i) {
        uint64_t sec = 0, usec = 0;
        if (get_proc_starttime(g_temp_pinned[i].pid, &sec, &usec) &&
            sec == g_temp_pinned[i].start_sec &&
            usec == g_temp_pinned[i].start_usec) {
            g_temp_pinned[w++] = g_temp_pinned[i];
        }
    }
    g_temp_pinned_count = w;
}

static void record_temp_pinned(pid_t pid, uint64_t start_sec, uint64_t start_usec) {
    if (tracked_contains(g_temp_pinned, g_temp_pinned_count, pid, start_sec, start_usec)) return;
    if (g_temp_pinned_count >= MAX_TEMP_PINNED / 2) {
        prune_dead_temp_pinned();
    }
    if (g_temp_pinned_count < MAX_TEMP_PINNED) {
        g_temp_pinned[g_temp_pinned_count++] = (tracked_proc_t){pid, start_sec, start_usec};
    }
}

static int get_process_priority(pid_t pid) {
    struct proc_taskallinfo tinfo;
    if (proc_pidinfo((int)pid, PROC_PIDTASKALLINFO, 0, &tinfo, (int)sizeof(tinfo)) == (int)sizeof(tinfo)) {
        return (int)tinfo.ptinfo.pti_priority;
    }
    return 31;
}

static void ensure_foreground_pcore(pid_t pid) {
    if (pid <= 1) return;
    if (getpriority(PRIO_DARWIN_PROCESS, (id_t)pid) > 0) {
        setpriority(PRIO_DARWIN_PROCESS, (id_t)pid, 0);
    }
    if (getpriority(PRIO_PROCESS, (id_t)pid) > 0) {
        setpriority(PRIO_PROCESS, (id_t)pid, 0);
    }
}

static void prune_dead_boosted(void) {
    size_t w = 0;
    for (size_t i = 0; i < g_boosted_pids_count; ++i) {
        uint64_t sec = 0, usec = 0;
        if (get_proc_starttime(g_boosted_pids[i].pid, &sec, &usec) &&
            sec == g_boosted_pids[i].start_sec &&
            usec == g_boosted_pids[i].start_usec) {
            g_boosted_pids[w++] = g_boosted_pids[i];
        }
    }
    g_boosted_pids_count = w;
}

static void boost_process_taskpolicy(pid_t pid, uint64_t start_sec, uint64_t start_usec, bool force_reapply) {
    if (pid <= 1) return;
    bool tracked = tracked_contains(g_boosted_pids, g_boosted_pids_count, pid, start_sec, start_usec);
    if (tracked && !force_reapply) return;

    char pid_str[32];
    snprintf(pid_str, sizeof(pid_str), "%d", (int)pid);
    char *argv[] = {
        "/usr/sbin/taskpolicy",
        "-B",
        "-t", "1",
        "-l", "1",
        "-p", pid_str,
        NULL
    };
    posix_spawn_file_actions_t fa;
    bool have_fa = (posix_spawn_file_actions_init(&fa) == 0);
    if (have_fa) {
        posix_spawn_file_actions_addopen(&fa, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
        posix_spawn_file_actions_addopen(&fa, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    }
    pid_t spawned_pid = 0;
    int sp_rc = posix_spawn(&spawned_pid, "/usr/sbin/taskpolicy", have_fa ? &fa : NULL, NULL, argv, environ);
    if (have_fa) {
        posix_spawn_file_actions_destroy(&fa);
    }
    if (sp_rc == 0) {
        int status = 0;
        if (waitpid(spawned_pid, &status, 0) == spawned_pid && WIFEXITED(status) && WEXITSTATUS(status) == 0) {
            if (!tracked) {
                if (g_boosted_pids_count >= MAX_BOOSTED_TRACK) {
                    prune_dead_boosted();
                }
                if (g_boosted_pids_count < MAX_BOOSTED_TRACK) {
                    g_boosted_pids[g_boosted_pids_count++] = (tracked_proc_t){pid, start_sec, start_usec};
                }
            }
        }
    }
}

static void enforce_bluetooth_a2dp_guard(bool force_active) {
    if (!force_active && !atomic_load(&g_cs2_running) && !atomic_load(&g_steam_running)) {
        return;
    }

    AudioObjectPropertyAddress defInAddr = {
        kAudioHardwarePropertyDefaultInputDevice,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    AudioDeviceID curIn = kAudioObjectUnknown;
    UInt32 sz = sizeof(curIn);
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &defInAddr, 0, NULL, &sz, &curIn) != noErr ||
        curIn == kAudioObjectUnknown) {
        return;
    }

    AudioObjectPropertyAddress tranAddr = {
        kAudioDevicePropertyTransportType,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    UInt32 tran = 0;
    sz = sizeof(tran);
    if (AudioObjectGetPropertyData(curIn, &tranAddr, 0, NULL, &sz, &tran) != noErr) {
        return;
    }

    // Only intervene when Bluetooth HFP hijacks the mic (dropping stereo A2DP to 16 kHz mono).
    // Wired 3.5mm headsets (BuiltIn) and USB microphones are untouched.
    if (tran != kAudioDeviceTransportTypeBluetooth && tran != kAudioDeviceTransportTypeBluetoothLE) {
        return;
    }

    AudioObjectPropertyAddress devsAddr = {
        kAudioHardwarePropertyDevices,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    UInt32 devsSize = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &devsAddr, 0, NULL, &devsSize) != noErr ||
        devsSize < sizeof(AudioDeviceID)) {
        return;
    }

    UInt32 count = devsSize / sizeof(AudioDeviceID);
    if (count > 64) count = 64;
    AudioDeviceID devs[64];
    devsSize = count * sizeof(AudioDeviceID);
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &devsAddr, 0, NULL, &devsSize, devs) != noErr) {
        return;
    }

    AudioObjectPropertyAddress inStreamsAddr = {
        kAudioDevicePropertyStreams,
        kAudioObjectPropertyScopeInput,
        kAudioObjectPropertyElementMain
    };

    for (UInt32 i = 0; i < count; ++i) {
        UInt32 dTran = 0;
        sz = sizeof(dTran);
        if (AudioObjectGetPropertyData(devs[i], &tranAddr, 0, NULL, &sz, &dTran) == noErr &&
            dTran == kAudioDeviceTransportTypeBuiltIn) {
            UInt32 streamSz = 0;
            if (AudioObjectGetPropertyDataSize(devs[i], &inStreamsAddr, 0, NULL, &streamSz) == noErr &&
                streamSz >= sizeof(AudioStreamID)) {
                AudioDeviceID builtInMic = devs[i];
                AudioObjectSetPropertyData(
                    kAudioObjectSystemObject,
                    &defInAddr,
                    0,
                    NULL,
                    sizeof(builtInMic),
                    &builtInMic
                );
                break;
            }
        }
    }
}

static OSStatus on_audio_device_changed(
    AudioObjectID inObjectID,
    UInt32 inNumberAddresses,
    const AudioObjectPropertyAddress *inAddresses,
    void *inClientData
) {
    (void)inObjectID;
    (void)inNumberAddresses;
    (void)inAddresses;
    (void)inClientData;
    if (atomic_load(&g_cs2_running) || atomic_load(&g_steam_running)) {
        atomic_store(&g_audio_guard_dirty, true);
    }
    return noErr;
}

static bool is_telemost_str(const char *s, size_t len) {
    if (!s || len == 0) return false;
    return contains_ci(s, len, "telemost") ||
           contains_ci(s, len, "\xd0\xa2\xd0\xb5\xd0\xbb\xd0\xb5\xd0\xbc\xd0\xbe\xd1\x81\xd1\x82") ||
           contains_ci(s, len, "\xd1\x82\xd0\xb5\xd0\xbb\xd0\xb5\xd0\xbc\xd0\xbe\xd1\x81\xd1\x82");
}

// Only truly disposable crash reporters that should yield
static bool is_disposable_helper(const char *s, size_t len) {
    return contains_ci(s, len, "steamerrorreporter") ||
           contains_ci(s, len, "crashhandler") ||
           contains_ci(s, len, "gldriverquery");
}

// ALL Steam / Voice / Wine runtime processes stay on P-cores at normal foreground priority!
static bool is_critical_wine_proc(const char *s, size_t len) {
    return contains_ci(s, len, "steam.exe") ||
           contains_ci(s, len, "steamwebhelper.exe") ||
           contains_ci(s, len, "gameoverlayui.exe") ||
           contains_ci(s, len, "steamservice.exe") ||
           contains_ci(s, len, "wineserver");
}

// Heavy non-interactive macOS background hogs ONLY.
// NEVER touches Discord, Telegram, Telemost, Spotify, Yandex Music, Happ, sing-box,
// xray, Antigravity, Claude, Terminal, iTerm, Steam, or coreaudiod.
static bool is_bg_hog_candidate(const char *comm) {
    if (!comm) return false;
    if (is_telemost_str(comm, strlen(comm))) return false;
    size_t clen = strlen(comm);
    return (strncasecmp(comm, "qemu", 4) == 0) ||
           (strcasecmp(comm, "UTM") == 0) ||
           (strncasecmp(comm, "com.apple.WebKit", 16) == 0) ||
           (strncasecmp(comm, "Wallpaper", 9) == 0) ||
           (strcasecmp(comm, "java") == 0) ||
           (strncasecmp(comm, "Microsoft ", 10) == 0) ||
           (strncasecmp(comm, "WordWidget", 10) == 0) ||
           (strncasecmp(comm, "ExcelWidget", 11) == 0) ||
           (strncasecmp(comm, "ApplicationsSto", 15) == 0) ||
           contains_ci(comm, clen, "storagemanag") ||
           (strncasecmp(comm, "photoanalysisd", 14) == 0) ||
           (strncasecmp(comm, "photolibraryd", 13) == 0) ||
           (strncasecmp(comm, "mediaanalysisd", 14) == 0) ||
           (strncasecmp(comm, "corespotlightd", 14) == 0) ||
           (strncasecmp(comm, "managedcorespot", 15) == 0) ||
           (strncasecmp(comm, "spotlightknowle", 15) == 0) ||
           (strncasecmp(comm, "mdworker", 8) == 0) ||
           (strncasecmp(comm, "mdbulkimport", 12) == 0) ||
           (strncasecmp(comm, "mdwrite", 7) == 0);
}

static int classify_process(pid_t pid, const char *p_comm, bool inspect_bg) {
    if (!p_comm) return PROC_OTHER;
    size_t comm_len = strlen(p_comm);

    if (contains_ci(p_comm, comm_len, "governor") ||
        contains_ci(p_comm, comm_len, "coreaudiod") ||
        is_telemost_str(p_comm, comm_len)) {
        return PROC_OTHER;
    }
    if (strcasecmp(p_comm, "wineserver") == 0) {
        return PROC_WINE_CRITICAL;
    }

    bool check_bg = inspect_bg && is_bg_hog_candidate(p_comm);
    bool check_wine = !check_bg && (
        contains_ci(p_comm, comm_len, "wine") ||
        contains_ci(p_comm, comm_len, "cross") ||
        contains_ci(p_comm, comm_len, "cs2") ||
        contains_ci(p_comm, comm_len, "steam") ||
        contains_ci(p_comm, comm_len, "crash") ||
        contains_ci(p_comm, comm_len, "gameo") ||
        contains_ci(p_comm, comm_len, "gldri") ||
        contains_ci(p_comm, comm_len, ".exe")
    );

    if (!check_wine && !check_bg) {
        return PROC_OTHER;
    }

    int mib[3] = { CTL_KERN, KERN_PROCARGS2, pid };
    size_t size = sizeof(g_argbuf);
    if (sysctl(mib, 3, g_argbuf, &size, NULL, 0) == 0 && size > sizeof(int)) {
        int argc = 0;
        memcpy(&argc, g_argbuf, sizeof(int));
        if (argc > 0 && argc < 4096) {
            size_t pos = sizeof(int);
            const char *exec_path = &g_argbuf[pos];
            size_t exec_len = strnlen(exec_path, size - pos);

            if (contains_ci(exec_path, exec_len, "governor")) {
                return PROC_OTHER;
            }
            if (!check_bg &&
                (strncmp(exec_path, "/System/Library/", 16) == 0 ||
                 strncmp(exec_path, "/usr/libexec/", 13) == 0)) {
                return PROC_OTHER;
            }

            if (check_bg) {
                if (is_telemost_str(exec_path, exec_len) ||
                    contains_ci(exec_path, exec_len, "antigravity") ||
                    contains_ci(exec_path, exec_len, "terminal") ||
                    contains_ci(exec_path, exec_len, "iterm") ||
                    contains_ci(exec_path, exec_len, "/happ.app/") ||
                    contains_ci(exec_path, exec_len, "sing-box") ||
                    contains_ci(exec_path, exec_len, "xray") ||
                    contains_ci(exec_path, exec_len, "/discord.app/") ||
                    contains_ci(exec_path, exec_len, "/telegram.app/") ||
                    contains_ci(exec_path, exec_len, "/spotify.app/") ||
                    contains_ci(exec_path, exec_len, "yandex") ||
                    contains_ci(exec_path, exec_len, "/claude") ||
                    contains_ci(exec_path, exec_len, "happier")) {
                    return PROC_OTHER;
                }
                if (contains_ci(exec_path, exec_len, "qemu-system") ||
                    contains_ci(exec_path, exec_len, "/utm.app/") ||
                    contains_ci(exec_path, exec_len, "com.apple.webkit.webcontent") ||
                    contains_ci(exec_path, exec_len, "com.apple.webkit.gpu") ||
                    contains_ci(exec_path, exec_len, "wallpaper") ||
                    contains_ci(exec_path, exec_len, "kotlin-lsp") ||
                    contains_ci(exec_path, exec_len, "/microsoft powerpoint.app/") ||
                    contains_ci(exec_path, exec_len, "/microsoft word.app/") ||
                    contains_ci(exec_path, exec_len, "/microsoft excel.app/") ||
                    contains_ci(exec_path, exec_len, "/storagemanagement.framework/") ||
                    contains_ci(exec_path, exec_len, "storageextension.appex/") ||
                    contains_ci(exec_path, exec_len, "storagemanagement.appex/") ||
                    contains_ci(exec_path, exec_len, "storagesettingsintentsextension.appex/") ||
                    contains_ci(exec_path, exec_len, "/photoanalysis.framework/") ||
                    contains_ci(exec_path, exec_len, "/mediaanalysis.framework/") ||
                    contains_ci(exec_path, exec_len, "/photolibraryservices.framework/") ||
                    contains_ci(exec_path, exec_len, "/metadata.framework/") ||
                    contains_ci(exec_path, exec_len, "spotlightknowledged")) {
                    return PROC_MACOS_TEMP_BG;
                }
                return PROC_OTHER;
            }

            bool is_wine_exec = contains_ci(exec_path, exec_len, "crossover") ||
                                contains_ci(exec_path, exec_len, "wine") ||
                                contains_ci(exec_path, exec_len, ".exe");

            bool saw_critical = false;
            bool saw_audio_service = false;
            bool saw_disposable = false;

            if (is_wine_exec) {
                if (contains_ci(exec_path, exec_len, "cs2.exe")) {
                    return PROC_CS2;
                }
                if (is_critical_wine_proc(exec_path, exec_len)) {
                    saw_critical = true;
                }
                if (is_disposable_helper(exec_path, exec_len)) {
                    saw_disposable = true;
                }
            }

            pos += exec_len;
            while (pos < size && g_argbuf[pos] == '\0') pos++;

            int seen_args = 0;
            while (pos < size && seen_args < argc) {
                const char *arg = &g_argbuf[pos];
                size_t alen = strnlen(arg, size - pos);
                if (contains_ci(arg, alen, "cs2.exe") &&
                    (is_wine_exec || contains_ci(arg, alen, "\\") || contains_ci(arg, alen, "/"))) {
                    return PROC_CS2;
                }
                if (contains_ci(arg, alen, "audio.mojom.audioservice")) {
                    saw_audio_service = true;
                }
                if (is_critical_wine_proc(arg, alen)) {
                    saw_critical = true;
                }
                if (is_disposable_helper(arg, alen)) {
                    saw_disposable = true;
                }
                pos += alen + 1;
                seen_args++;
            }

            if (saw_audio_service) {
                return PROC_WINE_AUDIO;
            }
            if (saw_critical) {
                return PROC_WINE_CRITICAL;
            }
            if (saw_disposable) {
                return PROC_WINE_DISCARDABLE;
            }
        }
    }

    if (check_bg) {
        return PROC_OTHER;
    }

    // Kernel p_comm fallback
    if (strcasecmp(p_comm, "cs2.exe") == 0) {
        return PROC_CS2;
    }
    if (strncasecmp(p_comm, "steamwebhelper", 14) == 0 ||
        strcasecmp(p_comm, "gameoverlayui.e") == 0 ||
        strcasecmp(p_comm, "steam.exe") == 0) {
        return PROC_WINE_CRITICAL;
    }
    if (strncasecmp(p_comm, "steamerrorrepor", 15) == 0 ||
        strncasecmp(p_comm, "crashhandler", 12) == 0 ||
        strncasecmp(p_comm, "gldriverquery", 13) == 0) {
        return PROC_WINE_DISCARDABLE;
    }
    return PROC_OTHER;
}

static void restore_temp_pinned(void) {
    if (g_temp_pinned_count == 0) return;
    for (size_t i = 0; i < g_temp_pinned_count; ++i) {
        pid_t pid = g_temp_pinned[i].pid;
        uint64_t sec = 0, usec = 0;
        if (get_proc_starttime(pid, &sec, &usec) &&
            sec == g_temp_pinned[i].start_sec &&
            usec == g_temp_pinned[i].start_usec) {
            setpriority(PRIO_DARWIN_PROCESS, (id_t)pid, 0);
        }
    }
    g_temp_pinned_count = 0;
}

static void restore_all_state(void) {
    restore_temp_pinned();
    g_boosted_pids_count = 0;
}

static void on_signal_exit(int sig) {
    (void)sig;
    g_should_exit = 1;
}

static void on_signal_prep(int sig) {
    (void)sig;
    g_prep_requested = 1;
}

static void query_audio_info(AudioObjectPropertySelector sel, Float64 *sr_out, UInt32 *buf_out) {
    *sr_out = 0.0;
    *buf_out = 0;
    AudioObjectPropertyAddress defAddr = {
        sel,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    AudioDeviceID dev = kAudioObjectUnknown;
    UInt32 sz = sizeof(dev);
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &defAddr, 0, NULL, &sz, &dev) != noErr ||
        dev == kAudioObjectUnknown) {
        return;
    }
    AudioObjectPropertyAddress srAddr = {
        kAudioDevicePropertyNominalSampleRate,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    sz = sizeof(*sr_out);
    AudioObjectGetPropertyData(dev, &srAddr, 0, NULL, &sz, sr_out);

    AudioObjectPropertyAddress bufAddr = {
        kAudioDevicePropertyBufferFrameSize,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    sz = sizeof(*buf_out);
    AudioObjectGetPropertyData(dev, &bufAddr, 0, NULL, &sz, buf_out);
}

static void get_lock_path(char *buf, size_t len) {
    const char *home = getenv("HOME");
    if (home && home[0] != '\0') {
        char dir[PATH_MAX];
        int dn = snprintf(dir, sizeof(dir), "%s/.cs2kit", home);
        if (dn > 0 && (size_t)dn < sizeof(dir)) {
            mkdir(dir, 0700);
            int fn = snprintf(buf, len, "%s/cs2_governor.lock", dir);
            if (fn > 0 && (size_t)fn < len) {
                return;
            }
        }
    }
    snprintf(buf, len, "/tmp/cs2_governor-%u.lock", (unsigned)getuid());
}

static void scan_processes(uid_t my_uid, bool verbose, bool allow_bg_pin) {
    int mib[4] = { CTL_KERN, KERN_PROC, KERN_PROC_UID, (int)my_uid };
    size_t bufSize = 0;
    if (sysctl(mib, 4, NULL, &bufSize, NULL, 0) != 0 || bufSize == 0) {
        return;
    }
    bufSize += bufSize / 4 + sizeof(struct kinfo_proc) * 16;
    struct kinfo_proc *procs = (struct kinfo_proc *)malloc(bufSize);
    if (!procs) return;

    if (sysctl(mib, 4, procs, &bufSize, NULL, 0) != 0) {
        free(procs);
        return;
    }

    size_t count = bufSize / sizeof(struct kinfo_proc);
    bool found_cs2 = false;
    bool found_steam = false;
    bool found_telemost = false;
    pid_t cs2_pid = 0;
    pid_t wineserver_pid = 0;
    tracked_proc_t critical_procs[MAX_CRITICAL_PROCS];
    int critical_pris[MAX_CRITICAL_PROCS];
    size_t critical_count = 0;
    size_t audio_count = 0;
    pid_t discardable_helpers[64];
    size_t helper_count = 0;
    tracked_proc_t bg_hogs[MAX_TEMP_PINNED];
    size_t bg_hog_count = 0;

    // Pass 1: Wine, CS2, Steam Voice, and Telemost
    for (size_t i = 0; i < count; ++i) {
        pid_t pid = procs[i].kp_proc.p_pid;
        if (pid <= 1) continue;
        const char *comm = procs[i].kp_proc.p_comm;
        if (is_telemost_str(comm, strlen(comm))) {
            found_telemost = true;
            ensure_foreground_pcore(pid);
            continue;
        }
        int kind = classify_process(pid, comm, false);
        if (kind == PROC_CS2 || kind == PROC_WINE_AUDIO || kind == PROC_WINE_CRITICAL) {
            if (kind == PROC_CS2) {
                found_cs2 = true;
                cs2_pid = pid;
            } else if (kind == PROC_WINE_AUDIO) {
                found_steam = true;
                audio_count++;
            } else {
                if (strcasecmp(comm, "wineserver") == 0) {
                    wineserver_pid = pid;
                } else if (!contains_ci(comm, strlen(comm), "steamserv")) {
                    found_steam = true;
                }
            }
            if (critical_count < MAX_CRITICAL_PROCS) {
                uint64_t sec = 0, usec = 0;
                if (get_proc_starttime(pid, &sec, &usec)) {
                    critical_procs[critical_count] = (tracked_proc_t){pid, sec, usec};
                    critical_pris[critical_count] = get_process_priority(pid);
                    critical_count++;
                }
            }
        } else if (kind == PROC_WINE_DISCARDABLE) {
            if (helper_count < 64) discardable_helpers[helper_count++] = pid;
        }
    }

    // Pass 2: Heavy non-interactive background hogs (ONLY while cs2.exe is running or --status)
    if (found_cs2 || verbose) {
        for (size_t i = 0; i < count; ++i) {
            pid_t pid = procs[i].kp_proc.p_pid;
            if (pid <= 1) continue;
            const char *comm = procs[i].kp_proc.p_comm;
            if (!is_bg_hog_candidate(comm)) continue;
            uint64_t sec = 0, usec = 0;
            if (found_cs2 && !verbose && get_proc_starttime(pid, &sec, &usec) &&
                tracked_contains(g_temp_pinned, g_temp_pinned_count, pid, sec, usec)) {
                if (bg_hog_count < MAX_TEMP_PINNED) {
                    bg_hogs[bg_hog_count++] = (tracked_proc_t){pid, sec, usec};
                }
                continue;
            }
            if (classify_process(pid, comm, true) == PROC_MACOS_TEMP_BG) {
                if (get_proc_starttime(pid, &sec, &usec) && bg_hog_count < MAX_TEMP_PINNED) {
                    bg_hogs[bg_hog_count++] = (tracked_proc_t){pid, sec, usec};
                }
            }
        }
    }
    free(procs);

    atomic_store(&g_cs2_running, found_cs2);
    atomic_store(&g_steam_running, found_steam);

    if (g_prep_requested) {
        g_prep_requested = 0;
        g_prep_until = time(NULL) + 25;
    }
    bool prep_window = (g_prep_until > 0 && time(NULL) <= g_prep_until);
    if (!prep_window) {
        g_prep_until = 0;
    }

    bool voice_or_game_active = found_cs2 || found_steam || prep_window;

    size_t newly_pinned = 0;
    if (!verbose) {
        if (voice_or_game_active) {
            // Keep ALL Steam, Steam Voice (renderer + AudioService), wineserver, and CS2 on P-cores!
            // Re-apply Tier-1 taskpolicy if macOS App Nap / QoS demoted any CEF helper below pri=20.
            for (size_t i = 0; i < critical_count; ++i) {
                ensure_foreground_pcore(critical_procs[i].pid);
                boost_process_taskpolicy(critical_procs[i].pid,
                                         critical_procs[i].start_sec,
                                         critical_procs[i].start_usec,
                                         critical_pris[i] < 20);
            }
            // Protect Bluetooth headsets from 16 kHz HFP drop
            enforce_bluetooth_a2dp_guard(false);
        } else {
            g_boosted_pids_count = 0;
        }

        if (allow_bg_pin && found_cs2) {
            for (size_t i = 0; i < helper_count; ++i) {
                setpriority(PRIO_DARWIN_PROCESS, (id_t)discardable_helpers[i], PRIO_DARWIN_BG);
            }
            for (size_t i = 0; i < bg_hog_count; ++i) {
                tracked_proc_t hp = bg_hogs[i];
                if (!tracked_contains(g_temp_pinned, g_temp_pinned_count, hp.pid, hp.start_sec, hp.start_usec) &&
                    getpriority(PRIO_DARWIN_PROCESS, (id_t)hp.pid) == 0) {
                    if (setpriority(PRIO_DARWIN_PROCESS, (id_t)hp.pid, PRIO_DARWIN_BG) == 0) {
                        record_temp_pinned(hp.pid, hp.start_sec, hp.start_usec);
                        newly_pinned++;
                    }
                }
            }
        } else if (allow_bg_pin) {
            restore_temp_pinned();
        }
    }

    if (verbose) {
        Float64 out_sr = 0.0, in_sr = 0.0;
        UInt32 out_buf = 0, in_buf = 0;
        query_audio_info(kAudioHardwarePropertyDefaultOutputDevice, &out_sr, &out_buf);
        query_audio_info(kAudioHardwarePropertyDefaultInputDevice, &in_sr, &in_buf);
        printf(
            "cs2_governor v4.4 (All-CEF TaskInfo Tier-1 Voice + A2DP Guard + Tournament): cs2_running=%d (pid=%d) | steam_running=%d | wineserver=%d | audio_svc=%zu | critical_procs=%zu | bg_hogs=%zu (newly_pinned=%zu) | telemost=%d | out=%.0fHz/%uf(%.2fms) | in=%.0fHz/%uf(%.2fms)\n",
            found_cs2 ? 1 : 0,
            (int)cs2_pid,
            found_steam ? 1 : 0,
            (int)wineserver_pid,
            audio_count,
            critical_count,
            bg_hog_count,
            newly_pinned,
            found_telemost ? 1 : 0,
            out_sr, out_buf, out_sr > 0.0 ? (out_buf * 1000.0) / out_sr : 0.0,
            in_sr, in_buf, in_sr > 0.0 ? (in_buf * 1000.0) / in_sr : 0.0
        );
    }
}

int main(int argc, char **argv) {
    signal(SIGINT, on_signal_exit);
    signal(SIGTERM, on_signal_exit);
    signal(SIGUSR1, on_signal_prep);

    uid_t my_uid = getuid();
    char lock_path[PATH_MAX];
    get_lock_path(lock_path, sizeof(lock_path));

    if (argc > 1 && strcmp(argv[1], "--prep-audio") == 0) {
        long daemon_pid = 0;
        int lfd = open(lock_path, O_RDONLY | O_NOFOLLOW);
        if (lfd >= 0) {
            FILE *fp = fdopen(lfd, "r");
            if (fp) {
                if (fscanf(fp, "%ld", &daemon_pid) != 1) daemon_pid = 0;
                fclose(fp);
            } else {
                close(lfd);
            }
        }
        char pname[64] = {0};
        if (daemon_pid > 1 &&
            proc_name((int)daemon_pid, pname, (uint32_t)sizeof(pname)) > 0 &&
            strcmp(pname, "cs2_governor") == 0 &&
            kill((pid_t)daemon_pid, SIGUSR1) == 0) {
            // Give daemon up to 350ms to wake from 200ms CFRunLoop slice
            usleep(350000);
            return 0;
        }
        enforce_bluetooth_a2dp_guard(true);
        return 0;
    }
    if (argc > 1 && strcmp(argv[1], "--once") == 0) {
        atomic_store(&g_cs2_running, true);
        atomic_store(&g_steam_running, true);
        enforce_bluetooth_a2dp_guard(true);
        scan_processes(my_uid, false, false);
        return 0;
    }
    if (argc > 1 && strcmp(argv[1], "--status") == 0) {
        scan_processes(my_uid, true, false);
        return 0;
    }

    int lock_fd = open(lock_path, O_CREAT | O_RDWR | O_NOFOLLOW, 0600);
    if (lock_fd < 0 || flock(lock_fd, LOCK_EX | LOCK_NB) != 0) {
        return 0;
    }
    if (ftruncate(lock_fd, 0) == 0) {
        char pid_buf[32];
        int n = snprintf(pid_buf, sizeof(pid_buf), "%d\n", (int)getpid());
        if (n > 0) (void)write(lock_fd, pid_buf, (size_t)n);
    }

    AudioObjectPropertyAddress defInAddr = {
        kAudioHardwarePropertyDefaultInputDevice,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    AudioObjectPropertyAddress defOutAddr = {
        kAudioHardwarePropertyDefaultOutputDevice,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain
    };
    AudioObjectAddPropertyListener(kAudioObjectSystemObject, &defInAddr, on_audio_device_changed, NULL);
    AudioObjectAddPropertyListener(kAudioObjectSystemObject, &defOutAddr, on_audio_device_changed, NULL);

    int ticks = 0;
    while (!g_should_exit) {
        if (atomic_exchange(&g_audio_guard_dirty, false)) {
            enforce_bluetooth_a2dp_guard(false);
        }
        int threshold = (atomic_load(&g_cs2_running) || atomic_load(&g_steam_running) || g_prep_until > 0) ? 3 : 20;
        if (ticks == 0 || g_prep_requested || ticks >= threshold) {
            scan_processes(my_uid, false, true);
            ticks = 0;
        }
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.2, false);
        ticks++;
    }
    restore_all_state();
    return 0;
}
