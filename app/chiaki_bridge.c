#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include <chiaki/base64.h>
#include <chiaki/common.h>
#include <chiaki/controller.h>
#include <chiaki/log.h>
#include <chiaki/remote/holepunch.h>
#include <chiaki/session.h>

#define CHIAKI_BRIDGE_AUDIO_BUFFER_SIZE 19200u

static pthread_mutex_t g_out_lock = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t g_running = 1;
static unsigned int g_audio_buffer_size = CHIAKI_BRIDGE_AUDIO_BUFFER_SIZE;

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
    uint8_t payload[14];
    payload[0] = header->channels;
    payload[1] = header->bits;
    uint32_t rate = header->rate;
    uint32_t fsize = header->frame_size;
    uint32_t abuf = g_audio_buffer_size;
    memcpy(payload + 2, &rate, 4);
    memcpy(payload + 6, &fsize, 4);
    memcpy(payload + 10, &abuf, 4);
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

static bool decode_bytes_b64_or_hex(const char *src, uint8_t *dst, size_t dst_len)
{
    if (!src || !*src) return false;
    size_t slen = strlen(src);
    if (slen == dst_len * 2) {
        for (size_t i = 0; i < dst_len; i++) {
            unsigned int byte = 0;
            if (sscanf(src + (i * 2), "%2x", &byte) != 1) return false;
            dst[i] = (uint8_t)byte;
        }
        return true;
    }
    size_t out_sz = dst_len;
    return chiaki_base64_decode(src, slen, dst, &out_sz) == CHIAKI_ERR_SUCCESS && out_sz == dst_len;
}

static ChiakiHolepunchSession setup_psn_holepunch(
    const char *psn_token,
    const char *device_name,
    ChiakiLog *log)
{
    ChiakiHolepunchDeviceInfo *devices = NULL;
    size_t device_count = 0;
    ChiakiErrorCode err = chiaki_holepunch_list_devices(
        psn_token, CHIAKI_HOLEPUNCH_CONSOLE_TYPE_PS5, &devices, &device_count, log);
    if (err != CHIAKI_ERR_SUCCESS || !devices || device_count == 0) {
        fprintf(stderr, "[chiaki-bridge] PSN list_devices failed: %s (count=%zu)\n",
                chiaki_error_string(err), device_count);
        if (devices) chiaki_holepunch_free_device_list(&devices);
        return NULL;
    }

    size_t chosen = 0;
    for (size_t i = 0; i < device_count; i++) {
        if (device_name && *device_name && strcmp(devices[i].device_name, device_name) == 0) {
            chosen = i;
            break;
        }
        if (devices[i].remoteplay_enabled) {
            chosen = i;
            if (!device_name || !*device_name) break;
        }
    }

    uint8_t device_uid[32];
    memcpy(device_uid, devices[chosen].device_uid, sizeof(device_uid));
    fprintf(stderr, "[chiaki-bridge] PSN selected console: %s\n", devices[chosen].device_name);
    chiaki_holepunch_free_device_list(&devices);

    ChiakiHolepunchSession hp = chiaki_holepunch_session_init(psn_token, log);
    if (!hp) {
        fprintf(stderr, "[chiaki-bridge] chiaki_holepunch_session_init failed\n");
        return NULL;
    }

    if ((err = chiaki_holepunch_session_create(hp)) != CHIAKI_ERR_SUCCESS ||
        (err = holepunch_session_create_offer(hp)) != CHIAKI_ERR_SUCCESS ||
        (err = chiaki_holepunch_session_start(hp, device_uid, CHIAKI_HOLEPUNCH_CONSOLE_TYPE_PS5)) != CHIAKI_ERR_SUCCESS) {
        fprintf(stderr, "[chiaki-bridge] PSN holepunch setup failed: %s\n", chiaki_error_string(err));
        chiaki_holepunch_session_fini(hp);
        return NULL;
    }

    fprintf(stderr, "[chiaki-bridge] Punching hole...\n");
    fflush(stderr);
    if ((err = chiaki_holepunch_session_punch_hole(hp, CHIAKI_HOLEPUNCH_PORT_TYPE_CTRL)) != CHIAKI_ERR_SUCCESS) {
        fprintf(stderr, "[chiaki-bridge] Failed to punch hole: %s\n", chiaki_error_string(err));
        chiaki_holepunch_session_fini(hp);
        return NULL;
    }
    fprintf(stderr, "[chiaki-bridge] Ctrl connected\n");
    fflush(stderr);

    return hp;
}

static unsigned int parse_positive_uint(const char *val, unsigned int fallback)
{
    if (!val || !*val) return fallback;
    char *end = NULL;
    unsigned long parsed = strtoul(val, &end, 10);
    if (end == val || parsed == 0 || parsed > 1000000UL) return fallback;
    return (unsigned int)parsed;
}

static void configure_video_profile(ChiakiConnectVideoProfile *profile)
{
    const char *res_env = getenv("CHIAKI_RESOLUTION");
    const char *fps_env = getenv("CHIAKI_FPS");
    const char *bitrate_env = getenv("CHIAKI_BITRATE");
    const char *codec_env = getenv("CHIAKI_CODEC");

    ChiakiVideoResolutionPreset res_preset = CHIAKI_VIDEO_RESOLUTION_PRESET_720p;
    if (res_env && strcmp(res_env, "1080p") == 0) {
        res_preset = CHIAKI_VIDEO_RESOLUTION_PRESET_1080p;
    }

    ChiakiVideoFPSPreset fps_preset = CHIAKI_VIDEO_FPS_PRESET_60;
    if (fps_env && strcmp(fps_env, "30") == 0) {
        fps_preset = CHIAKI_VIDEO_FPS_PRESET_30;
    }

    chiaki_connect_video_profile_preset(profile, res_preset, fps_preset);

    unsigned int bitrate = parse_positive_uint(bitrate_env, 10000u);
    if (bitrate > 0) {
        profile->bitrate = bitrate;
    }

    if (codec_env && (strcmp(codec_env, "h265") == 0 || strcmp(codec_env, "hevc") == 0)) {
        profile->codec = CHIAKI_CODEC_H265;
    } else {
        profile->codec = CHIAKI_CODEC_H264;
    }

    fprintf(stderr,
            "[chiaki-bridge] video_profile=%ux%u@%ufps bitrate=%ukbps codec=%s audio_buffer_size=%u\n",
            profile->width,
            profile->height,
            profile->max_fps,
            profile->bitrate,
            chiaki_codec_name(profile->codec),
            g_audio_buffer_size);
    fflush(stderr);
}

int main(void)
{
    setvbuf(stdin, NULL, _IONBF, 0);
    setvbuf(stdout, NULL, _IONBF, 0);

    const char *psn_token = getenv("PSN_OAUTH_TOKEN");
    const char *psn_account_id = getenv("PSN_ACCOUNT_ID");
    const char *psn_device_name = getenv("PSN_DEVICE_NAME");
    const char *host = getenv("PS5_HOST");
    const char *regist_key = getenv("PS5_REGIST_KEY");
    const char *morning_b64 = getenv("PS5_MORNING");
    g_audio_buffer_size = parse_positive_uint(getenv("CHIAKI_AUDIO_BUFFER_SIZE"), CHIAKI_BRIDGE_AUDIO_BUFFER_SIZE);

    bool use_psn = (psn_token && *psn_token && psn_account_id && *psn_account_id);
    bool use_local = (host && *host && regist_key && *regist_key);

    if (!use_psn && !use_local) {
        fprintf(stderr, "[chiaki-bridge] set PSN_OAUTH_TOKEN + PSN_ACCOUNT_ID (or PS5_HOST + PS5_REGIST_KEY)\n");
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

    if (use_psn) {
        if (!decode_bytes_b64_or_hex(psn_account_id, info.psn_account_id, sizeof(info.psn_account_id))) {
            fprintf(stderr, "[chiaki-bridge] invalid PSN_ACCOUNT_ID format\n");
            return 2;
        }
        info.holepunch_session = setup_psn_holepunch(psn_token, psn_device_name, &log);
        if (!info.holepunch_session) {
            return 1;
        }
    } else {
        info.host = host;
    }

    if (regist_key && *regist_key) {
        size_t rlen = strlen(regist_key);
        if (rlen > CHIAKI_SESSION_AUTH_SIZE) rlen = CHIAKI_SESSION_AUTH_SIZE;
        memcpy(info.regist_key, regist_key, rlen);
    }

    if (morning_b64 && *morning_b64) {
        decode_bytes_b64_or_hex(morning_b64, info.morning, sizeof(info.morning));
    }

    configure_video_profile(&info.video_profile);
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
