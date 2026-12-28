// GPL-3.0-or-later. Gebaseerd op native/receiver.c uit iphone-native-mirror
// (Jose Mosciaro) en de ontvangerkern van UxPlay. Aangepast 28-12-2026:
// geen telefoon-koppeling, 1080p, tijdstempels, geluid.
// Beeld (H.264) en geluid (AAC-ELD) gaan samen naar stdout, zie emit().
#include "raop.h"
#include "raop_ntp.h"
#include <arpa/inet.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t running = 1;
static bool preflight(void *cls) { (void)cls; return true; }
static void mirror_state(void *cls, bool active) {
    (void)cls;
    fprintf(stderr, "AIRPLAY-SESSION %s\n", active ? "started" : "stopped");
}
static void stop(int sig) { (void)sig; running = 0; }
static void noop(void *cls) { (void)cls; }
static int connections = 0;
static void conn_open(void *cls) { (void)cls; fprintf(stderr, "AIRPLAY-CONN %d\n", __sync_add_and_fetch(&connections, 1)); }
static void conn_closed(void *cls) { (void)cls; fprintf(stderr, "AIRPLAY-CONN %d\n", __sync_sub_and_fetch(&connections, 1)); }
static void flush(void *cls) { (void)cls; fprintf(stderr, "AIRPLAY-FLUSH\n"); }
static void format(void *cls, unsigned char *ct, unsigned short *spf, bool *screen, bool *media, uint64_t *f) {
    (void)cls; fprintf(stderr, "AIRPLAY-FORMAT ct=%d spf=%d screen=%d media=%d format=0x%llx\n", *ct, *spf, *screen, *media, *f);
}
static void reset(void *cls, reset_type_t reason) { (void)cls; (void)reason; }
static void conn_reset(void *cls, int reason) { (void)cls; (void)reason; }
// stdout per pakket: soort ('V' beeld, 'A' geluid bij beeld, 'L' alleen geluid), uint32 lengte, uint64 aankomst ns,
// uint64 afspeeltijd volgens de Mac ns (0 = onbekend), data. Alles big endian.
// Bij 'L' is de afspeeltijd omgerekend naar CLOCK_UPTIME_RAW, de klok van Pythons time.monotonic.
static void put64(unsigned char *p, uint64_t v) { for (int i = 7; i >= 0; i--) { p[i] = v & 255; v >>= 8; } }
static void emit(char kind, const unsigned char *data, int len, uint64_t media) {
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
    unsigned char h[21]; h[0] = (unsigned char)kind;
    uint32_t n = htonl((uint32_t)len); memcpy(h + 1, &n, 4);
    put64(h + 5, (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec);
    put64(h + 13, media);
    flockfile(stdout); // beeld en geluid komen uit verschillende threads
    if (fwrite(h, 21, 1, stdout) != 1 || fwrite(data, 1, len, stdout) != (size_t)len || fflush(stdout)) running = 0;
    funlockfile(stdout);
}
// Hoe lang tot dit geluid moet klinken, in ns. In echte sessies geeft UxPlay hier 0 (client_time_received wordt
// nergens waar); dan nemen we de vaste voorsprong van AirPlay aan. De correctie voor 1900/1970 is voorzorg.
static int64_t play_ahead(uint64_t play, uint64_t now) {
    const int64_t second = 1000000000ll, epoch = 2208988800ll * second;
    static int said = 0;
    int64_t raw = (int64_t)(play - now), ahead = raw;
    if (ahead > epoch / 2) ahead -= epoch;
    if (ahead < -epoch / 2) ahead += epoch;
    bool known = play && ahead > -2 * second && ahead < 5 * second;
    if (!known) ahead = 1750 * 1000000ll;
    if (said++ % 2000 == 0)
        fprintf(stderr, "AIRPLAY-AHEAD %.3f s (%s, onbewerkt %.3f)\n", ahead / 1e9, known ? "gemeten" : "aangenomen", raw / 1e9);
    return ahead;
}
static void audio(void *cls, raop_ntp_t *ntp, audio_decode_struct *data) {
    (void)cls;
    static int seen = -1;
    if (seen != data->ct) { seen = data->ct; fprintf(stderr, "AIRPLAY-AUDIO ct=%d\n", seen); }
    if (data->ct == 8 && data->data_len > 0) emit('A', data->data, data->data_len, data->ntp_time_remote); // AAC-ELD
    if (data->ct == 2 && data->data_len > 0) { // ALAC: geluid zonder beeld, komt ruim voor de afspeeltijd
        int64_t ahead = play_ahead(data->ntp_time_local, raop_ntp_get_local_time());
        emit('L', data->data, data->data_len, (uint64_t)((int64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) + ahead));
    }
}
static double volume(void *cls) { (void)cls; return 0.0; }
static void set_volume(void *cls, float db) { (void)cls; fprintf(stderr, "AIRPLAY-VOLUME %.2f\n", db); }
static int codec(void *cls, video_codec_t value) {
    (void)cls; return value == VIDEO_CODEC_H264 ? 0 : -1;
}
static void size(void *cls, float *sw, float *sh, float *w, float *h) {
    (void)cls; (void)sw; (void)sh;
    fprintf(stderr, "AIRPLAY-SIZE %.0fx%.0f\n", *w, *h);
}
static void video(void *cls, raop_ntp_t *ntp, video_decode_struct *data) {
    (void)cls; (void)ntp;
    if (data->data_len <= 0 || data->is_h265) return;
    emit('V', data->data, data->data_len, data->ntp_time_remote);
}
static void log_message(void *cls, int level, const char *message) {
    (void)cls; (void)level; fprintf(stderr, "%s\n", message);
}
static int dimension(const char *key, int fallback) {
    const char *value = getenv(key);
    if (!value) return fallback;
    char *end = NULL;
    long parsed = strtol(value, &end, 10);
    if (!end || *end || parsed < 320 || parsed > 8192) {
        fprintf(stderr, "Invalid %s (expected 320..8192 pixels)\n", key); exit(1);
    }
    return (int)parsed;
}
int main(int argc, char **argv) {
    const char *name = argc > 1 ? argv[1] : "Cast-test";
    unsigned char hw[6] = {0};
    const char *device_id = getenv("MIRROR_DEVICE_ID");
    if (!device_id) device_id = "02:43:41:53:54:01";
    unsigned int parsed[6];
    if (sscanf(device_id, "%2x:%2x:%2x:%2x:%2x:%2x", &parsed[0], &parsed[1], &parsed[2], &parsed[3], &parsed[4], &parsed[5]) != 6) {
        fprintf(stderr, "Invalid MIRROR_DEVICE_ID\n"); return 1;
    }
    for (int i = 0; i < 6; i++) hw[i] = parsed[i];
    signal(SIGINT, stop); signal(SIGTERM, stop); signal(SIGPIPE, stop);
    int error = 0;
    ntp_global_init();
    dnssd_t *dns = dnssd_init(name, strlen(name), (const char *)hw, 6, 0, &error);
    if (!dns || error) { fprintf(stderr, "DNS init failed: %d\n", error); return 1; }
#ifdef UXPLAY_HAVE_APPLE_P2P
    dnssd_set_peer_to_peer(dns, getenv("MIRROR_P2P") != NULL);
#endif
    // Match UxPlay's mirror-only feature set and force H.264.
    const int off[] = {0, 3, 4, 8, 23, 24, 26, 29, 31, 42};
    for (size_t i = 0; i < sizeof(off)/sizeof(off[0]); i++)
        dnssd_set_airplay_features(dns, off[i], 0);
    if (getenv("MIRROR_AUDIO_ONLY")) { // speaker: geen foto's, diavoorstelling of schermsynchronisatie
        const int screen[] = {1, 5, 7};
        for (size_t i = 0; i < sizeof(screen)/sizeof(screen[0]); i++) dnssd_set_airplay_features(dns, screen[i], 0);
    }
    raop_callbacks_t cb = {0};
    cb.audio_process = audio; cb.video_process = video;
    cb.conn_init = conn_open; cb.conn_destroy = conn_closed; cb.audio_get_format = format; cb.conn_feedback = noop;
    cb.conn_reset = conn_reset; cb.video_reset = reset;
    cb.audio_flush = flush; cb.video_flush = noop;
    cb.video_pause = noop; cb.video_resume = noop;
    cb.audio_set_client_volume = volume; cb.audio_set_volume = set_volume; cb.audio_stop_coverart_rendering = noop;
    cb.video_set_codec = codec; cb.video_report_size = size;
    cb.mirror_video_running = mirror_state;
    cb.mirror_preflight = preflight;
    raop_t *raop = raop_init(&cb);
    if (!raop) return 1;
    raop_set_log_callback(raop, log_message, NULL);
    raop_set_log_level(raop, 6);
    if (raop_init2(raop, 0, device_id, "")) return 1;
    raop_set_dnssd(raop, dns);
    raop_set_plist(raop, "width", dimension("MIRROR_WIDTH", 1920));
    raop_set_plist(raop, "height", dimension("MIRROR_HEIGHT", 1080));
    const char *fps = getenv("MIRROR_FPS"); // 30 of 60
    int rate = fps && !strcmp(fps, "60") ? 60 : 30;
    raop_set_plist(raop, "maxFPS", rate);
    const char *event_port = getenv("MIRROR_EVENT_PORT");
    if (event_port) {
        char *end = NULL;
        long value = strtol(event_port, &end, 10);
        if (!*event_port || *end || value < 1 || value > 65535) return 1;
        raop_set_plist(raop, "eventPort", (int)value);
    }
    unsigned short tcp[2] = {0}, udp[3] = {0}, port = 0;
    raop_set_tcp_ports(raop, tcp); raop_set_udp_ports(raop, udp);
    if (raop_start_httpd(raop, &port) < 0) return 1;
    raop_set_port(raop, port);
    if (dnssd_register_raop(dns, port) || dnssd_register_airplay(dns, port)) return 1;
    fprintf(stderr, "AIRPLAY-READY %s port=%u\n", name, port);
    unsigned int seconds = 0;
    pid_t parent = getppid();
    while (running) {
        if (getppid() != parent) break; // het programma dat ons startte is weg
#ifdef EXTERNAL_DNS_SD
        fd_set fds; FD_ZERO(&fds); int max = -1;
        int a = dnssd_get_service_fd(dns, 0), b = dnssd_get_service_fd(dns, 1);
        if (a >= 0) { FD_SET(a, &fds); max = a; }
        if (b >= 0) { FD_SET(b, &fds); if (b > max) max = b; }
        struct timeval timeout = {1, 0};
        if (select(max + 1, &fds, NULL, NULL, &timeout) > 0) {
            if (a >= 0 && FD_ISSET(a, &fds)) dnssd_process_service(dns, 0);
            if (b >= 0 && FD_ISSET(b, &fds)) dnssd_process_service(dns, 1);
        }
#else
        sleep(1);
        // De mDNS-kant werd een keer doof na enkele minuten; daarom elke 30 s opnieuw aanmelden.
        if (running && ++seconds % 30 == 0 && dnssd_refresh(dns)) fprintf(stderr, "AIRPLAY-MDNS refresh failed\n");
#endif
    }
    dnssd_unregister_airplay(dns); dnssd_unregister_raop(dns);
    raop_destroy(raop); dnssd_destroy(dns);
    return 0;
}
