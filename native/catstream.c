/*
 * catstream.c - CatTrace 树莓派采集/推流层 C 语言实现（对照原型）
 *
 * 直接通过 V4L2 读取 USB 摄像头输出的硬件 MJPEG 帧，再以 HTTP multipart
 * (multipart/x-mixed-replace; boundary=frame) 推送，协议与
 * scripts/pi_phone_demo.py 的 /stream、/snapshot.jpg、/stats 兼容。
 *
 * 零第三方依赖：只用 C11 + POSIX + Linux V4L2。
 * 编译：gcc -O2 -Wall -Wextra -pthread -o catstream catstream.c
 * 运行：./catstream --device /dev/video0 --port 8000 --fps 24 --wb-temp 4000
 *
 * 注意：本程序只替代「采帧 + JPEG 推流」这一层，不含 YOLO / 猫脸识别。
 * 识别仍由 Python 侧的 ONNX Runtime 完成；若后续要整体迁到 C，可用
 * ONNX Runtime C API 接入同一份共享帧缓冲。
 */

#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define MAX_FRAME_BYTES (2 * 1024 * 1024)
#define V4L2_BUFFERS 4
#define HTTP_BACKLOG 16

typedef struct {
    uint8_t *data;
    size_t len;
    uint64_t seq;
} Frame;

typedef struct {
    void *ptr;
    size_t len;
} MmapBuf;

typedef struct {
    const char *device;
    int port;
    int fps;
    int width;
    int height;
    int wb_temp;   /* 开尔文；0 表示不改白平衡 */
    int verbose;
} Config;

static Config g_cfg = {
    .device = "/dev/video0",
    .port = 8000,
    .fps = 24,
    .width = 640,
    .height = 480,
    .wb_temp = 4000,
    .verbose = 0,
};

static volatile sig_atomic_t g_running = 1;
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_cond = PTHREAD_COND_INITIALIZER;
static Frame g_frame;
static uint8_t *g_frame_storage = NULL;
static uint64_t g_frames = 0;
static uint64_t g_slow_clients = 0;
static double g_fps_smooth = 0.0;
static double g_start_ts = 0.0;

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void log_msg(const char *fmt, ...) {
    va_list ap;
    fprintf(stderr, "[catstream] ");
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fprintf(stderr, "\n");
}

static void on_signal(int sig) {
    (void)sig;
    g_running = 0;
    pthread_cond_broadcast(&g_cond);
}

/* ---------- V4L2 采集线程 ---------- */

static int xioctl(int fd, unsigned long request, void *arg) {
    int r;
    do {
        r = ioctl(fd, request, arg);
    } while (r == -1 && errno == EINTR);
    return r;
}

static void set_control(int fd, uint32_t id, int32_t value) {
    struct v4l2_control ctrl;
    memset(&ctrl, 0, sizeof(ctrl));
    ctrl.id = id;
    ctrl.value = value;
    if (xioctl(fd, VIDIOC_S_CTRL, &ctrl) == -1) {
        log_msg("V4L2 控制 0x%08x=%d 设置失败（忽略）: %s", id, value, strerror(errno));
    }
}

static void *capture_thread(void *arg) {
    int fd = *(int *)arg;
    MmapBuf bufs[V4L2_BUFFERS];
    memset(bufs, 0, sizeof(bufs));

    struct v4l2_requestbuffers req;
    memset(&req, 0, sizeof(req));
    req.count = V4L2_BUFFERS;
    req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    req.memory = V4L2_MEMORY_MMAP;
    if (xioctl(fd, VIDIOC_REQBUFS, &req) == -1 || req.count < 1) {
        log_msg("VIDIOC_REQBUFS 失败: %s", strerror(errno));
        return NULL;
    }

    unsigned int nbuf = req.count < V4L2_BUFFERS ? req.count : V4L2_BUFFERS;
    unsigned int mapped = 0;
    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    int streaming = 0;

    for (unsigned int i = 0; i < nbuf; i++) {
        struct v4l2_buffer buf;
        memset(&buf, 0, sizeof(buf));
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = i;
        if (xioctl(fd, VIDIOC_QUERYBUF, &buf) == -1) {
            log_msg("VIDIOC_QUERYBUF[%u] 失败: %s", i, strerror(errno));
            goto cleanup;
        }
        bufs[i].len = buf.length;
        bufs[i].ptr = mmap(NULL, buf.length, PROT_READ | PROT_WRITE,
                           MAP_SHARED, fd, buf.m.offset);
        if (bufs[i].ptr == MAP_FAILED) {
            bufs[i].ptr = NULL;
            log_msg("mmap[%u] 失败: %s", i, strerror(errno));
            goto cleanup;
        }
        mapped++;
        if (xioctl(fd, VIDIOC_QBUF, &buf) == -1) {
            log_msg("VIDIOC_QBUF[%u] 失败: %s", i, strerror(errno));
            goto cleanup;
        }
    }

    if (xioctl(fd, VIDIOC_STREAMON, &type) == -1) {
        log_msg("VIDIOC_STREAMON 失败: %s", strerror(errno));
        goto cleanup;
    }
    streaming = 1;
    log_msg("V4L2 采集已启动: %s %dx%d MJPG, 目标 %d fps",
            g_cfg.device, g_cfg.width, g_cfg.height, g_cfg.fps);

    const double interval = g_cfg.fps > 0 ? 1.0 / (double)g_cfg.fps : 0.0;
    double last = now_sec();

    while (g_running) {
        double started = now_sec();

        fd_set fds;
        FD_ZERO(&fds);
        FD_SET(fd, &fds);
        struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
        int ready = select(fd + 1, &fds, NULL, NULL, &tv);
        if (ready <= 0) {
            if (ready < 0 && errno != EINTR) log_msg("select 失败: %s", strerror(errno));
            continue;
        }

        struct v4l2_buffer buf;
        memset(&buf, 0, sizeof(buf));
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        if (xioctl(fd, VIDIOC_DQBUF, &buf) == -1) {
            if (errno != EINTR && errno != EAGAIN) log_msg("VIDIOC_DQBUF 失败: %s", strerror(errno));
            continue;
        }

        if (buf.index < nbuf) {
            const uint8_t *jpg = (const uint8_t *)bufs[buf.index].ptr;
            size_t len = buf.bytesused < bufs[buf.index].len ? buf.bytesused : bufs[buf.index].len;
            /* 校验 JPEG SOI 标记，滤掉摄像头偶发的空/无效缓冲 */
            if (len > 1024 && len <= MAX_FRAME_BYTES && jpg[0] == 0xFF && jpg[1] == 0xD8) {
                double t = now_sec();
                double dt = t - last;
                last = t;
                double inst_fps = dt > 0 ? 1.0 / dt : 0.0;

                pthread_mutex_lock(&g_lock);
                memcpy(g_frame_storage, jpg, len);
                g_frame.data = g_frame_storage;
                g_frame.len = len;
                g_frame.seq++;
                g_frames++;
                g_fps_smooth = g_fps_smooth > 0
                    ? 0.9 * g_fps_smooth + 0.1 * inst_fps
                    : inst_fps;
                pthread_cond_broadcast(&g_cond);
                pthread_mutex_unlock(&g_lock);

                if (g_cfg.verbose && (g_frames % 48 == 0)) {
                    log_msg("帧 %llu: %.1f fps, %zu bytes",
                            (unsigned long long)g_frames, g_fps_smooth, len);
                }
            }
        }

        if (xioctl(fd, VIDIOC_QBUF, &buf) == -1) {
            log_msg("VIDIOC_QBUF 归还失败: %s", strerror(errno));
        }

        double wait = interval - (now_sec() - started);
        if (wait > 0) {
            struct timespec ts;
            ts.tv_sec = (time_t)wait;
            ts.tv_nsec = (long)((wait - (double)ts.tv_sec) * 1e9);
            nanosleep(&ts, NULL);
        }
    }

cleanup:
    if (streaming) {
        xioctl(fd, VIDIOC_STREAMOFF, &type);
        log_msg("V4L2 采集已停止，共 %llu 帧", (unsigned long long)g_frames);
    }
    for (unsigned int i = 0; i < mapped; i++) {
        if (bufs[i].ptr) munmap(bufs[i].ptr, bufs[i].len);
    }
    return NULL;
}

/* ---------- HTTP 服务 ---------- */

static int write_all(int fd, const void *data, size_t len) {
    const uint8_t *p = (const uint8_t *)data;
    while (len > 0) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static int send_jpeg_part(int fd, const uint8_t *jpg, size_t len) {
    char head[160];
    int hlen = snprintf(head, sizeof(head),
                        "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %zu\r\n\r\n",
                        len);
    if (hlen <= 0 || write_all(fd, head, (size_t)hlen) != 0) return -1;
    if (write_all(fd, jpg, len) != 0) return -1;
    return write_all(fd, "\r\n", 2);
}

/* 取最新帧的独立副本，避免持锁慢发阻塞采集线程 */
static int latest_frame_copy(uint8_t **out, size_t *out_len, uint64_t *out_seq,
                             uint64_t after_seq, int wait_ms) {
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += wait_ms / 1000;
    deadline.tv_nsec += (long)((wait_ms % 1000) * 1000000L);
    if (deadline.tv_nsec >= 1000000000L) {
        deadline.tv_sec++;
        deadline.tv_nsec -= 1000000000L;
    }

    pthread_mutex_lock(&g_lock);
    while (g_running && g_frame.seq <= after_seq) {
        if (pthread_cond_timedwait(&g_cond, &g_lock, &deadline) == ETIMEDOUT) {
            pthread_mutex_unlock(&g_lock);
            return 0;
        }
    }
    if (g_frame.seq <= after_seq || !g_frame.data) {
        pthread_mutex_unlock(&g_lock);
        return 0;
    }
    size_t len = g_frame.len;
    uint8_t *copy = (uint8_t *)malloc(len);
    if (!copy) {
        pthread_mutex_unlock(&g_lock);
        return -1;
    }
    memcpy(copy, g_frame.data, len);
    *out = copy;
    *out_len = len;
    *out_seq = g_frame.seq;
    pthread_mutex_unlock(&g_lock);
    return 1;
}

static void handle_client(int fd) {
    /* 慢客户端 2 秒发送超时：宁可自己掉帧，也不让 Send-Q 无限堆积 */
    struct timeval snd_timo = { .tv_sec = 2, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &snd_timo, sizeof(snd_timo));
    struct timeval rcv_timo = { .tv_sec = 5, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &rcv_timo, sizeof(rcv_timo));

    /* HTTP 头可能分片到达，循环读满请求头再解析，避免把 /stream 误判成 / */
    char req[4096];
    size_t total = 0;
    while (total < sizeof(req) - 1 && g_running) {
        ssize_t n = recv(fd, req + total, sizeof(req) - 1 - total, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        total += (size_t)n;
        req[total] = '\0';
        if (strstr(req, "\r\n\r\n") || strstr(req, "\n\n")) break;
    }
    if (total == 0) {
        close(fd);
        return;
    }

    char path[512] = "/";
    if (sscanf(req, "GET %511s", path) != 1) path[0] = '/';

    if (strncmp(path, "/stream", 7) == 0) {
        static const char *hdr =
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
            "Cache-Control: no-store, max-age=0\r\n"
            "Connection: close\r\n\r\n";
        if (write_all(fd, hdr, strlen(hdr)) != 0) { close(fd); return; }

        uint64_t last_seq = 0;
        while (g_running) {
            uint8_t *jpg = NULL;
            size_t len = 0;
            uint64_t seq = 0;
            int r = latest_frame_copy(&jpg, &len, &seq, last_seq, 2000);
            if (r <= 0) {
                free(jpg);
                if (r < 0 || !g_running) break;
                continue;
            }
            int ok = send_jpeg_part(fd, jpg, len);
            free(jpg);
            if (ok != 0) {
                /* 发送超时或断连：记一次慢客户端，主动断开以免堆积缓冲 */
                __atomic_fetch_add(&g_slow_clients, 1, __ATOMIC_RELAXED);
                break;
            }
            last_seq = seq;
        }
    } else if (strncmp(path, "/snapshot.jpg", 13) == 0) {
        uint8_t *jpg = NULL;
        size_t len = 0;
        uint64_t seq = 0;
        int r = latest_frame_copy(&jpg, &len, &seq, 0, 2000);
        if (r <= 0 || !jpg) {
            const char *nf = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n";
            write_all(fd, nf, strlen(nf));
        } else {
            char hdr[160];
            int hlen = snprintf(hdr, sizeof(hdr),
                "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n"
                "Content-Length: %zu\r\nCache-Control: no-store\r\n\r\n", len);
            if (write_all(fd, hdr, (size_t)hlen) == 0) write_all(fd, jpg, len);
            free(jpg);
        }
    } else if (strncmp(path, "/stats", 6) == 0) {
        double fps, uptime;
        uint64_t frames;
        size_t bytes;
        pthread_mutex_lock(&g_lock);
        fps = g_fps_smooth;
        frames = g_frames;
        bytes = g_frame.len;
        pthread_mutex_unlock(&g_lock);
        uptime = now_sec() - g_start_ts;

        uint64_t slow = __atomic_load_n(&g_slow_clients, __ATOMIC_RELAXED);
        char body[512];
        int blen = snprintf(body, sizeof(body),
            "{\"source\":\"c-v4l2-mjpg\",\"device\":\"%s\","
            "\"width\":%d,\"height\":%d,\"stream_fps\":%.2f,"
            "\"stream_frames\":%llu,\"frame_bytes\":%zu,"
            "\"uptime_s\":%.1f,\"wb_temp\":%d,\"slow_clients\":%llu}\n",
            g_cfg.device, g_cfg.width, g_cfg.height, fps,
            (unsigned long long)frames, bytes, uptime, g_cfg.wb_temp,
            (unsigned long long)slow);
        char hdr[160];
        int hlen = snprintf(hdr, sizeof(hdr),
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            "Content-Length: %d\r\nCache-Control: no-store\r\n\r\n", blen);
        write_all(fd, hdr, (size_t)hlen);
        write_all(fd, body, (size_t)blen);
    } else if (strcmp(path, "/") == 0) {
        static const char *body =
            "CatTrace C stream (V4L2 MJPG)\n"
            "GET /stream           MJPEG live\n"
            "GET /snapshot.jpg     latest JPEG\n"
            "GET /stats            JSON stats\n";
        char hdr[160];
        int hlen = snprintf(hdr, sizeof(hdr),
            "HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
            "Content-Length: %zu\r\n\r\n", strlen(body));
        write_all(fd, hdr, (size_t)hlen);
        write_all(fd, body, strlen(body));
    } else {
        static const char *nf =
            "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n";
        write_all(fd, nf, strlen(nf));
    }
    close(fd);
}

typedef struct {
    int fd;
} ClientArg;

static void *client_thread(void *arg) {
    ClientArg *ca = (ClientArg *)arg;
    handle_client(ca->fd);
    free(ca);
    return NULL;
}

static int http_server(void) {
    int srv = socket(AF_INET, SOCK_STREAM, 0);
    if (srv < 0) { log_msg("socket 失败: %s", strerror(errno)); return -1; }
    int yes = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)g_cfg.port);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        log_msg("bind :%d 失败: %s", g_cfg.port, strerror(errno));
        close(srv);
        return -1;
    }
    if (listen(srv, HTTP_BACKLOG) < 0) {
        log_msg("listen 失败: %s", strerror(errno));
        close(srv);
        return -1;
    }
    log_msg("HTTP 推流已监听 :%d", g_cfg.port);

    while (g_running) {
        struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
        fd_set fds;
        FD_ZERO(&fds);
        FD_SET(srv, &fds);
        int ready = select(srv + 1, &fds, NULL, NULL, &tv);
        if (ready <= 0) continue;

        int cfd = accept(srv, NULL, NULL);
        if (cfd < 0) continue;
        ClientArg *ca = (ClientArg *)malloc(sizeof(ClientArg));
        if (!ca) { close(cfd); continue; }
        ca->fd = cfd;
        pthread_t tid;
        if (pthread_create(&tid, NULL, client_thread, ca) != 0) {
            log_msg("pthread_create 失败: %s", strerror(errno));
            free(ca);
            close(cfd);
        } else {
            pthread_detach(tid);
        }
    }
    close(srv);
    return 0;
}

/* ---------- 入口 ---------- */

static void usage(const char *prog) {
    printf("用法: %s [选项]\n"
           "  --device PATH   摄像头设备（默认 /dev/video0）\n"
           "  --port N        HTTP 端口（默认 8000）\n"
           "  --fps N         推流目标帧率（默认 24）\n"
           "  --width N       宽度（默认 640）\n"
           "  --height N      高度（默认 480）\n"
           "  --wb-temp N     白平衡开尔文，0=不改（默认 4000）\n"
           "  -v              打印帧率日志\n"
           "  -h              显示帮助\n", prog);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--device") == 0 && i + 1 < argc) g_cfg.device = argv[++i];
        else if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) g_cfg.port = atoi(argv[++i]);
        else if (strcmp(argv[i], "--fps") == 0 && i + 1 < argc) g_cfg.fps = atoi(argv[++i]);
        else if (strcmp(argv[i], "--width") == 0 && i + 1 < argc) g_cfg.width = atoi(argv[++i]);
        else if (strcmp(argv[i], "--height") == 0 && i + 1 < argc) g_cfg.height = atoi(argv[++i]);
        else if (strcmp(argv[i], "--wb-temp") == 0 && i + 1 < argc) g_cfg.wb_temp = atoi(argv[++i]);
        else if (strcmp(argv[i], "-v") == 0) g_cfg.verbose = 1;
        else if (strcmp(argv[i], "-h") == 0) { usage(argv[0]); return 0; }
        else { fprintf(stderr, "未知参数: %s\n", argv[i]); usage(argv[0]); return 2; }
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    g_frame_storage = (uint8_t *)malloc(MAX_FRAME_BYTES);
    if (!g_frame_storage) { log_msg("分配帧缓冲失败"); return 1; }
    g_start_ts = now_sec();

    int fd = open(g_cfg.device, O_RDWR | O_NONBLOCK);
    if (fd < 0) { log_msg("打开 %s 失败: %s", g_cfg.device, strerror(errno)); return 1; }

    struct v4l2_capability cap;
    memset(&cap, 0, sizeof(cap));
    if (xioctl(fd, VIDIOC_QUERYCAP, &cap) == -1) {
        log_msg("VIDIOC_QUERYCAP 失败: %s", strerror(errno));
        close(fd);
        return 1;
    }
    if (!(cap.capabilities & V4L2_CAP_VIDEO_CAPTURE)) {
        log_msg("%s 不支持视频采集", g_cfg.device);
        close(fd);
        return 1;
    }

    struct v4l2_format fmt;
    memset(&fmt, 0, sizeof(fmt));
    fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    fmt.fmt.pix.width = (uint32_t)g_cfg.width;
    fmt.fmt.pix.height = (uint32_t)g_cfg.height;
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG;
    fmt.fmt.pix.field = V4L2_FIELD_ANY;
    if (xioctl(fd, VIDIOC_S_FMT, &fmt) == -1) {
        log_msg("VIDIOC_S_FMT 失败: %s", strerror(errno));
        close(fd);
        return 1;
    }
    g_cfg.width = (int)fmt.fmt.pix.width;
    g_cfg.height = (int)fmt.fmt.pix.height;
    if (fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_MJPEG) {
        log_msg("摄像头拒绝 MJPG，实际像素格式 0x%08x", fmt.fmt.pix.pixelformat);
    }

    if (g_cfg.wb_temp > 0) {
        set_control(fd, V4L2_CID_AUTO_WHITE_BALANCE, 0);
        set_control(fd, V4L2_CID_WHITE_BALANCE_TEMPERATURE, g_cfg.wb_temp);
    }

    pthread_t cap_tid;
    if (pthread_create(&cap_tid, NULL, capture_thread, &fd) != 0) {
        log_msg("采集线程启动失败: %s", strerror(errno));
        close(fd);
        return 1;
    }

    int rc = http_server();
    g_running = 0;
    pthread_cond_broadcast(&g_cond);
    pthread_join(cap_tid, NULL);
    close(fd);
    free(g_frame_storage);
    return rc;
}
