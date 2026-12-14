#include <chiaki/base64.h>
#include <chiaki/common.h>
#include <chiaki/controller.h>
#include <chiaki/log.h>
#include <chiaki/session.h>

#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static pthread_mutex_t g_out_lock = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t g_running = 1;

static void write_packet(uint8_t type, const void *data, uint32_t len)
{
    uint8_t header[5];
    header[0] = type;
    header[1] = (uint8_t)(len & 0xff);
    header[2] = (uint8_t)((len >> 8) & 0xff);
    header[3] = (uint8_t)((len >> 16) & 0xff);
    header[4] = (uint8_t)((len >> 24) & 0xff);

    pthread_mutex_lock(&g_out_lock);
    fwrite(header, 1, sizeof(header), stdout);
    if (len > 0 && data != NULL) {
        fwrite(data, 1, len, stdout);
    }
    fflush(stdout);
    pthread_mutex_unlock(&g_out_lock);
}

static void log_to_stderr(ChiakiLogLevel level, const char *msg, void *user)
{
    (void)user;
    fprintf(stderr, "[chiaki:%c] %s\n", chiaki_log_level_char(level), msg);
    fflush(stderr);
}

static bool on_video_sample(uint8_t *buf, size_t buf_size, int32_t frames_lost, bool frame_recovered, void *user)
{
    (void)frames_lost;
    (void)frame_recovered;
    (void)user;
    if (buf != NULL && buf_size > 0 && buf_size <= UINT32_MAX) {
        write_packet('V', buf, (uint32_t)buf_size);
    }
    return true;
}

static void on_audio_header(ChiakiAudioHeader *header, void *user)
{
    (void)user;
    if (!header) return;
    uint8_t payload[10];
    payload[0] = header->channels;
    payload[1] = header->bits;
    uint32_t rate = header->rate;
    uint32_t fsize = header->frame_size;
    memcpy(payload + 2, &rate, 4);
    memcpy(payload + 6, &fsize, 4);
    write_packet('H', payload, sizeof(payload));
}

static void on_audio_frame(uint8_t *buf, size_t buf_size, void *user)
{
    (void)user;
    if (buf != NULL && buf_size > 0 && buf_size <= UINT32_MAX) {
        write_packet('A', buf, (uint32_t)buf_size);
    }
}

static void on_event(ChiakiEvent *event, void *user)
{
    (void)user;
    if (!event) return;
    if (event->type == CHIAKI_EVENT_CONNECTED) {
        fprintf(stderr, "[chiaki-bridge] connected to console\n");
        fflush(stderr);
    } else if (event->type == CHIAKI_EVENT_QUIT) {
        fprintf(stderr, "[chiaki-bridge] quit event: %s\n",
                chiaki_quit_reason_string(event->quit.reason));
        fflush(stderr);
        g_running = 0;
    }
}

static void handle_sig(int sig)
{
    (void)sig;
    g_running = 0;
}

static void *stdin_controller_loop(void *arg)
{
    ChiakiSession *session = (ChiakiSession *)arg;
    char line[256];
    ChiakiControllerState state;
    struct pollfd pfd = { .fd = STDIN_FILENO, .events = POLLIN };

    while (g_running) {
        int rc = poll(&pfd, 1, 200);
        if (rc < 0) break;
        if (rc == 0) continue;
        if (fgets(line, sizeof(line), stdin) == NULL) break;

        unsigned int btns = 0;
        unsigned int l2 = 0, r2 = 0;
        int lx = 0, ly = 0, rx = 0, ry = 0;

        if (sscanf(line, "C %u %u %u %d %d %d %d", &btns, &l2, &r2, &lx, &ly, &rx, &ry) == 7) {
            chiaki_controller_state_set_idle(&state);
            state.buttons = (uint32_t)btns;
            state.l2_state = (uint8_t)(l2 > 255 ? 255 : l2);
            state.r2_state = (uint8_t)(r2 > 255 ? 255 : r2);
            state.left_x = (int16_t)lx;
            state.left_y = (int16_t)ly;
            state.right_x = (int16_t)rx;
            state.right_y = (int16_t)ry;
            chiaki_session_set_controller_state(session, &state);
        }
    }

    g_running = 0;
    chiaki_session_stop(session);
    return NULL;
}

int main(void)
{
    const char *host = getenv("PS5_HOST");
    const char *regist_key = getenv("PS5_REGIST_KEY");
    const char *morning_b64 = getenv("PS5_MORNING");

    if (!host || !*host || !regist_key || !*regist_key) {
        fprintf(stderr, "[chiaki-bridge] PS5_HOST and PS5_REGIST_KEY are required\n");
        return 2;
    }

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);

    if (chiaki_lib_init() != CHIAKI_ERR_SUCCESS) {
        fprintf(stderr, "[chiaki-bridge] chiaki_lib_init failed\n");
        return 1;
    }

    ChiakiLog log;
    chiaki_log_init(&log, CHIAKI_LOG_INFO | CHIAKI_LOG_WARNING | CHIAKI_LOG_ERROR, log_to_stderr, NULL);

    ChiakiConnectInfo info;
    memset(&info, 0, sizeof(info));
    info.ps5 = true;
    info.host = host;

    size_t rlen = strlen(regist_key);
    if (rlen > CHIAKI_SESSION_AUTH_SIZE) {
        rlen = CHIAKI_SESSION_AUTH_SIZE;
    }
    memcpy(info.regist_key, regist_key, rlen);

    if (morning_b64 && *morning_b64) {
        size_t out_sz = sizeof(info.morning);
        chiaki_base64_decode(morning_b64, strlen(morning_b64), info.morning, &out_sz);
    }

    chiaki_connect_video_profile_preset(
        &info.video_profile,
        CHIAKI_VIDEO_RESOLUTION_PRESET_1080p,
        CHIAKI_VIDEO_FPS_PRESET_30
    );
    info.video_profile_auto_downgrade = true;
    info.enable_dualsense = true;

    ChiakiSession session;
    ChiakiErrorCode err = chiaki_session_init(&session, &info, &log);
    if (err != CHIAKI_ERR_SUCCESS) {
        fprintf(stderr, "[chiaki-bridge] chiaki_session_init failed: %s\n", chiaki_error_string(err));
        return 1;
    }

    chiaki_session_set_event_cb(&session, on_event, NULL);
    chiaki_session_set_video_sample_cb(&session, on_video_sample, NULL);

    ChiakiAudioSink audio_sink = {
        .user = NULL,
        .header_cb = on_audio_header,
        .frame_cb = on_audio_frame,
    };
    chiaki_session_set_audio_sink(&session, &audio_sink);

    err = chiaki_session_start(&session);
    if (err != CHIAKI_ERR_SUCCESS) {
        fprintf(stderr, "[chiaki-bridge] chiaki_session_start failed: %s\n", chiaki_error_string(err));
        chiaki_session_fini(&session);
        return 1;
    }

    pthread_t stdin_thread;
    pthread_create(&stdin_thread, NULL, stdin_controller_loop, &session);

    chiaki_session_join(&session);
    g_running = 0;
    pthread_join(stdin_thread, NULL);
    chiaki_session_fini(&session);
    return 0;
}
