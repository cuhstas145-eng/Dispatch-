#include <GLFW/glfw3.h>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <vector>
#include <algorithm>

#if defined(_MSC_VER)
#pragma comment(lib, "opengl32.lib")
#endif

struct V3 { float x, y, z; };
struct Q4 { float w, x, y, z; };

static V3 v3(float x, float y, float z) { V3 r = { x, y, z }; return r; }
static V3 operator+(V3 a, V3 b) { return v3(a.x + b.x, a.y + b.y, a.z + b.z); }
static V3 operator-(V3 a, V3 b) { return v3(a.x - b.x, a.y - b.y, a.z - b.z); }
static V3 operator*(V3 a, float s) { return v3(a.x * s, a.y * s, a.z * s); }
static float dot(V3 a, V3 b) { return a.x * b.x + a.y * b.y + a.z * b.z; }
static V3 cross(V3 a, V3 b) {
    return v3(a.y * b.z - a.z * b.y, a.z * b.x - a.x * b.z, a.x * b.y - a.y * b.x);
}
static float len(V3 a) { return std::sqrt(dot(a, a)); }
static V3 norm(V3 a) {
    float l = len(a);
    if (l < 1e-9f) return v3(0, 1, 0);
    return a * (1.0f / l);
}
static float clamp01(float x) { return x < 0 ? 0 : (x > 1 ? 1 : x); }
static float smooth(float a, float b, float x) {
    float t = clamp01((x - a) / (b - a));
    return t * t * (3 - 2 * t);
}
static V3 mix(V3 a, V3 b, float t) { return a * (1 - t) + b * t; }

static Q4 qmul(Q4 a, Q4 b) {
    Q4 r;
    r.w = a.w * b.w - a.x * b.x - a.y * b.y - a.z * b.z;
    r.x = a.w * b.x + a.x * b.w + a.y * b.z - a.z * b.y;
    r.y = a.w * b.y - a.x * b.z + a.y * b.w + a.z * b.x;
    r.z = a.w * b.z + a.x * b.y - a.y * b.x + a.z * b.w;
    return r;
}
static V3 qrot(Q4 q, V3 v) {
    V3 u = v3(q.x, q.y, q.z);
    V3 t = cross(u, v) * 2.0f;
    return v + t * q.w + cross(u, t);
}

static const float PI = 3.14159265f;
static const float G = 9.81f;
static const float BR = 0.0286f;
static const float HX = 1.27f;
static const float HZ = 0.635f;
static const float CW = 0.05f;
static const float CH = 0.037f;
static const float RAILW = 0.2f;
static const float RX = HX + CW + RAILW;
static const float RZ = HZ + CW + RAILW;
static const float RTOP = 0.05f;
static const float FLOORY = -0.8f;
static const float CEILY = 2.6f;
static const float WALLX = 5.0f;
static const float WALLZ = 4.0f;
static const float LAMPY = 1.05f;
static const float LAMPR = 0.28f;
static const V3 lampPos[2] = { { -0.6f, 1.05f, 0.0f },{ 0.6f, 1.05f, 0.0f } };
static const V3 CLOTH = { 0.05f, 0.42f, 0.16f };
static const V3 RAILC = { 0.33f, 0.16f, 0.07f };
static const V3 LAMPEMIT = { 7.0f, 6.4f, 5.2f };

static const float MU_S = 0.2f;
static const float MU_R = 0.012f;
static const float E_B = 0.96f;
static const float E_W = 0.78f;
static const float MU_W = 0.15f;

struct Pocket { float x, z, r; };
static const Pocket pockets[6] = {
    { -HX, -HZ, 0.07f },{ 0.0f, -HZ, 0.065f },{ HX, -HZ, 0.07f },
    { -HX, HZ, 0.07f },{ 0.0f, HZ, 0.065f },{ HX, HZ, 0.07f }
};

struct Ball {
    V3 p;
    float vx, vz, wx, wy, wz;
    Q4 q;
    bool in;
    float fall;
    float px, pz;
    int num;
    V3 col;
    bool stripe;
};

static std::vector<Ball> balls;
static int pocketed = 0;
static float aimA = 0.0f;
static float power = 0.4f;
static float spinX = 0.0f;
static float spinY = 0.0f;
static bool freeCam = false;
static float camYaw = 0.8f;
static float camPitch = 0.35f;
static float camDist = 0.9f;
static unsigned int rng = 12345u;

static float frand() {
    rng = rng * 1664525u + 1013904223u;
    return (float)(rng >> 8) / 16777216.0f;
}

static const int NLON = 48;
static const int NLAT = 32;
static V3 sphN[(NLAT + 1) * (NLON + 1)];
static float bPos[(NLAT + 1) * (NLON + 1) * 3];
static float bCol[(NLAT + 1) * (NLON + 1) * 3];
static unsigned int ballIdx[NLAT * NLON * 6];
static const int SLON = 10;
static const int SLAT = 6;
static float shSph[(SLAT + 1) * (SLON + 1)][3];
static std::vector<float> stPos, stCol;
static std::vector<float> shP;
static std::vector<unsigned int> shI;
static std::vector<float> cuePos, cueCol;

static void initMeshes() {
    for (int i = 0; i <= NLAT; i++) {
        float th = PI * i / NLAT;
        for (int j = 0; j <= NLON; j++) {
            float ph = 2.0f * PI * j / NLON;
            sphN[i * (NLON + 1) + j] = v3(std::sin(th) * std::cos(ph), std::cos(th), std::sin(th) * std::sin(ph));
        }
    }
    int n = 0;
    for (int i = 0; i < NLAT; i++) {
        for (int j = 0; j < NLON; j++) {
            unsigned int a = i * (NLON + 1) + j;
            unsigned int b = a + 1;
            unsigned int c = a + (NLON + 1);
            unsigned int d = c + 1;
            ballIdx[n++] = a; ballIdx[n++] = c; ballIdx[n++] = d;
            ballIdx[n++] = a; ballIdx[n++] = d; ballIdx[n++] = b;
        }
    }
    for (int i = 0; i <= SLAT; i++) {
        float th = PI * i / SLAT;
        for (int j = 0; j <= SLON; j++) {
            float ph = 2.0f * PI * j / SLON;
            float* q = shSph[i * (SLON + 1) + j];
            q[0] = std::sin(th) * std::cos(ph);
            q[1] = std::cos(th);
            q[2] = std::sin(th) * std::sin(ph);
        }
    }
}

static V3 lit(V3 P, V3 N, V3 base) {
    float s = 0.20f + 0.20f * (0.5f + 0.5f * N.y);
    for (int i = 0; i < 2; i++) {
        V3 Lv = lampPos[i] - P;
        float d2 = dot(Lv, Lv);
        float d = std::sqrt(d2);
        if (d < 1e-5f) continue;
        V3 L = Lv * (1.0f / d);
        float ndl = std::max(0.0f, dot(N, L));
        float ly = std::max(0.0f, L.y);
        float sp = 0.28f + 0.72f * ly * ly * ly;
        s += 1.8f * ndl * sp / (1.0f + 0.8f * d2);
    }
    return base * s;
}

static V3 floorBase(V3 P) {
    int a = (int)std::floor(P.x / 0.25f) + (int)std::floor(P.z / 0.25f);
    return (a & 1) ? v3(0.42f, 0.26f, 0.14f) : v3(0.52f, 0.33f, 0.18f);
}

static V3 wallBase(float y) {
    return y < 0.4f ? v3(0.45f, 0.27f, 0.14f) : v3(0.62f, 0.56f, 0.46f);
}

static bool inWindow(float x, float y) {
    if (std::fabs(y - 1.05f) > 0.85f) return false;
    return std::fabs(x + 2.5f) < 0.8f || std::fabs(x) < 0.8f || std::fabs(x - 2.5f) < 0.8f;
}

static V3 envColor(V3 P, V3 R) {
    if (R.y < -1e-5f && P.y > 0.0f) {
        float t = -P.y / R.y;
        V3 Q = P + R * t;
        if (std::fabs(Q.x) < RX && std::fabs(Q.z) < RZ) {
            bool cloth = std::fabs(Q.x) < HX + CW && std::fabs(Q.z) < HZ + CW;
            return lit(Q, v3(0, 1, 0), cloth ? CLOTH : RAILC);
        }
    }
    float tb = 1e9f;
    int hit = -1;
    float t;
    if (R.y < -1e-5f) { t = (FLOORY - P.y) / R.y; if (t > 1e-5f && t < tb) { tb = t; hit = 0; } }
    if (R.y > 1e-5f) { t = (CEILY - P.y) / R.y; if (t > 1e-5f && t < tb) { tb = t; hit = 1; } }
    if (R.x > 1e-5f) { t = (WALLX - P.x) / R.x; if (t > 1e-5f && t < tb) { tb = t; hit = 2; } }
    else if (R.x < -1e-5f) { t = (-WALLX - P.x) / R.x; if (t > 1e-5f && t < tb) { tb = t; hit = 3; } }
    if (R.z > 1e-5f) { t = (WALLZ - P.z) / R.z; if (t > 1e-5f && t < tb) { tb = t; hit = 4; } }
    else if (R.z < -1e-5f) { t = (-WALLZ - P.z) / R.z; if (t > 1e-5f && t < tb) { tb = t; hit = 5; } }
    if (hit < 0) return v3(0, 0, 0);
    if (R.y > 1e-5f && P.y < LAMPY) {
        float tl = (LAMPY - P.y) / R.y;
        if (tl < tb) {
            for (int i = 0; i < 2; i++) {
                float hx = P.x + R.x * tl - lampPos[i].x;
                float hz = P.z + R.z * tl - lampPos[i].z;
                float dd = std::sqrt(hx * hx + hz * hz);
                if (dd < LAMPR + 0.03f) {
                    float a = smooth(LAMPR, LAMPR - 0.03f, dd);
                    return mix(v3(0.06f, 0.30f, 0.14f), LAMPEMIT, a);
                }
            }
        }
    }
    V3 Q = P + R * tb;
    switch (hit) {
    case 0: return lit(Q, v3(0, 1, 0), floorBase(Q));
    case 1: return v3(0.05f, 0.05f, 0.05f);
    case 2: return lit(Q, v3(-1, 0, 0), wallBase(Q.y));
    case 3: return lit(Q, v3(1, 0, 0), wallBase(Q.y));
    case 4:
        if (inWindow(Q.x, Q.y)) return v3(1.0f, 1.15f, 1.3f);
        return lit(Q, v3(0, 0, -1), wallBase(Q.y));
    default:
        if (inWindow(Q.x, Q.y)) return v3(1.0f, 1.15f, 1.3f);
        return lit(Q, v3(0, 0, 1), wallBase(Q.y));
    }
}

static V3 numColor(int n) {
    static const V3 pal[7] = {
        { 0.95f, 0.80f, 0.05f },{ 0.05f, 0.15f, 0.75f },{ 0.85f, 0.05f, 0.05f },
        { 0.40f, 0.05f, 0.50f },{ 0.95f, 0.40f, 0.02f },{ 0.02f, 0.45f, 0.12f },
        { 0.50f, 0.05f, 0.05f }
    };
    if (n == 8) return v3(0.02f, 0.02f, 0.02f);
    if (n == 0) return v3(0.95f, 0.95f, 0.92f);
    return pal[n > 8 ? n - 9 : n - 1];
}

static Ball makeBall(float x, float z, int n) {
    Ball b;
    b.p = v3(x, BR, z);
    b.vx = b.vz = b.wx = b.wy = b.wz = 0.0f;
    Q4 qz = { 0.70710678f, 0.0f, 0.0f, 0.70710678f };
    float a = frand() * 2.0f * PI;
    Q4 qy = { std::cos(a * 0.5f), 0.0f, std::sin(a * 0.5f), 0.0f };
    b.q = qmul(qy, qz);
    b.in = false;
    b.fall = 0.0f;
    b.px = b.pz = 0.0f;
    b.num = n;
    b.col = numColor(n);
    b.stripe = n > 8;
    return b;
}

static void resetGame() {
    balls.clear();
    pocketed = 0;
    power = 0.4f;
    spinX = spinY = 0.0f;
    aimA = 0.0f;
    balls.push_back(makeBall(-0.635f, 0.0f, 0));
    static const int order[15] = { 1, 9, 2, 10, 8, 3, 11, 4, 12, 5, 13, 6, 14, 7, 15 };
    int k = 0;
    float gap = 2.0f * BR + 0.0004f;
    for (int i = 0; i < 5; i++) {
        for (int j = 0; j <= i; j++) {
            float x = 0.635f + i * gap * 0.8660254f;
            float z = (j - i * 0.5f) * gap;
            balls.push_back(makeBall(x, z, order[k++]));
        }
    }
}

static bool anyMoving() {
    for (size_t i = 0; i < balls.size(); i++) {
        const Ball& b = balls[i];
        if (b.in) {
            if (b.p.y > -0.12f) return true;
            continue;
        }
        if (std::fabs(b.vx) + std::fabs(b.vz) > 0.0f) return true;
        if (std::fabs(b.wx) + std::fabs(b.wz) > 0.0f) return true;
    }
    return false;
}

static void rotateBall(Ball& b, float h) {
    float w = std::sqrt(b.wx * b.wx + b.wy * b.wy + b.wz * b.wz);
    if (w < 1e-6f) return;
    float a = w * h * 0.5f;
    float s = std::sin(a) / w;
    Q4 dq = { std::cos(a), b.wx * s, b.wy * s, b.wz * s };
    Q4 r = qmul(dq, b.q);
    float l = std::sqrt(r.w * r.w + r.x * r.x + r.y * r.y + r.z * r.z);
    b.q.w = r.w / l;
    b.q.x = r.x / l;
    b.q.y = r.y / l;
    b.q.z = r.z / l;
}

static void stepBall(Ball& b, float h) {
    float ux = b.vx + BR * b.wz;
    float uz = b.vz - BR * b.wx;
    float us = std::sqrt(ux * ux + uz * uz);
    if (us > 1e-3f) {
        float a = MU_S * G;
        float tmax = us / (3.5f * a);
        float t = std::min(h, tmax);
        float nx = ux / us;
        float nz = uz / us;
        b.vx -= a * nx * t;
        b.vz -= a * nz * t;
        b.wx += a * nz / (0.4f * BR) * t;
        b.wz -= a * nx / (0.4f * BR) * t;
        if (tmax <= h) {
            b.wz = -b.vx / BR;
            b.wx = b.vz / BR;
        }
    }
    else {
        float sp = std::sqrt(b.vx * b.vx + b.vz * b.vz);
        float dec = MU_R * G * h;
        if (sp <= dec) {
            b.vx = b.vz = 0.0f;
            b.wx = b.wz = 0.0f;
        }
        else {
            float k = (sp - dec) / sp;
            b.vx *= k;
            b.vz *= k;
            b.wz = -b.vx / BR;
            b.wx = b.vz / BR;
        }
    }
    b.wy *= 1.0f - 1.5f * h;
    b.p.x += b.vx * h;
    b.p.z += b.vz * h;
    rotateBall(b, h);
}

static void cushion(Ball& b, float nx, float nz) {
    float vn = b.vx * nx + b.vz * nz;
    if (vn <= 0.0f) return;
    float tx = -nz;
    float tz = nx;
    float vt = b.vx * tx + b.vz * tz;
    float ut = vt - b.wy * BR;
    float mx = MU_W * (1.0f + E_W) * vn;
    float lim = std::fabs(ut) / 3.5f;
    float dv = std::min(mx, lim);
    if (ut > 0.0f) dv = -dv;
    b.vx += dv * tx;
    b.vz += dv * tz;
    b.wy -= 2.5f * dv / BR;
    b.vx -= (1.0f + E_W) * vn * nx;
    b.vz -= (1.0f + E_W) * vn * nz;
}

static void physicsStep(float h) {
    for (size_t i = 0; i < balls.size(); i++) {
        Ball& b = balls[i];
        if (b.in) continue;
        stepBall(b, h);
        bool got = false;
        for (int k = 0; k < 6; k++) {
            float dx = b.p.x - pockets[k].x;
            float dz = b.p.z - pockets[k].z;
            if (dx * dx + dz * dz < pockets[k].r * pockets[k].r) {
                b.in = true;
                b.fall = 0.0f;
                b.px = pockets[k].x;
                b.pz = pockets[k].z;
                b.vx = b.vz = 0.0f;
                b.wx = b.wy = b.wz = 0.0f;
                if (b.num > 0) pocketed++;
                got = true;
                break;
            }
        }
        if (got) continue;
        if (b.p.x > HX - BR) { b.p.x = HX - BR; cushion(b, 1.0f, 0.0f); }
        if (b.p.x < -HX + BR) { b.p.x = -HX + BR; cushion(b, -1.0f, 0.0f); }
        if (b.p.z > HZ - BR) { b.p.z = HZ - BR; cushion(b, 0.0f, 1.0f); }
        if (b.p.z < -HZ + BR) { b.p.z = -HZ + BR; cushion(b, 0.0f, -1.0f); }
    }
    for (size_t i = 0; i < balls.size(); i++) {
        if (balls[i].in) continue;
        for (size_t j = i + 1; j < balls.size(); j++) {
            if (balls[j].in) continue;
            Ball& a = balls[i];
            Ball& c = balls[j];
            float dx = c.p.x - a.p.x;
            float dz = c.p.z - a.p.z;
            float d2 = dx * dx + dz * dz;
            if (d2 >= 4.0f * BR * BR || d2 < 1e-10f) continue;
            float d = std::sqrt(d2);
            float nx = dx / d;
            float nz = dz / d;
            float ov = 2.0f * BR - d;
            a.p.x -= nx * ov * 0.5f;
            a.p.z -= nz * ov * 0.5f;
            c.p.x += nx * ov * 0.5f;
            c.p.z += nz * ov * 0.5f;
            float rel = (a.vx - c.vx) * nx + (a.vz - c.vz) * nz;
            if (rel > 0.0f) {
                float imp = 0.5f * (1.0f + E_B) * rel;
                a.vx -= imp * nx;
                a.vz -= imp * nz;
                c.vx += imp * nx;
                c.vz += imp * nz;
            }
        }
    }
}

static void respawnCue() {
    Ball& c = balls[0];
    c.in = false;
    c.fall = 0.0f;
    c.vx = c.vz = c.wx = c.wy = c.wz = 0.0f;
    for (int tries = 0; tries < 9; tries++) {
        c.p = v3(-0.635f, BR, ((tries & 1) ? 1.0f : -1.0f) * 0.07f * ((tries + 1) / 2));
        bool ok = true;
        for (size_t k = 1; k < balls.size(); k++) {
            if (balls[k].in) continue;
            float dx = balls[k].p.x - c.p.x;
            float dz = balls[k].p.z - c.p.z;
            if (dx * dx + dz * dz < 4.4f * BR * BR) ok = false;
        }
        if (ok) break;
    }
}

static void updateFalls(float dt) {
    for (size_t i = 0; i < balls.size(); i++) {
        Ball& b = balls[i];
        if (!b.in) continue;
        b.fall += dt;
        float k = std::min(1.0f, 10.0f * dt);
        b.p.x += (b.px - b.p.x) * k;
        b.p.z += (b.pz - b.p.z) * k;
        b.p.y -= 0.9f * dt;
        if (i == 0 && b.p.y < -0.12f) respawnCue();
    }
}

static void shoot() {
    Ball& c = balls[0];
    V3 d = v3(std::cos(aimA), 0.0f, std::sin(aimA));
    float v0 = power * 6.0f;
    c.vx = d.x * v0;
    c.vz = d.z * v0;
    float k = 2.5f * v0 * 0.6f / BR;
    V3 ud = cross(v3(0, 1, 0), d);
    c.wx += k * spinY * ud.x;
    c.wz += k * spinY * ud.z;
    c.wy += k * spinX;
}

static V3 ballPattern(const Ball& b, V3 nl) {
    V3 c = b.col;
    if (b.num == 0) {
        float a = smooth(0.97f, 0.985f, std::fabs(nl.x));
        return mix(c, v3(0.8f, 0.05f, 0.05f), a);
    }
    if (b.stripe) {
        float s = smooth(0.48f, 0.54f, std::fabs(nl.y));
        c = mix(c, v3(0.95f, 0.95f, 0.9f), s);
    }
    float a = smooth(0.92f, 0.935f, std::fabs(nl.x));
    c = mix(c, v3(0.95f, 0.95f, 0.92f), a);
    float k = smooth(0.985f, 0.99f, std::fabs(nl.x));
    c = mix(c, v3(0.05f, 0.05f, 0.05f), k);
    return c;
}

static void drawBall(const Ball& b, V3 eye) {
    Q4 qc = { b.q.w, -b.q.x, -b.q.y, -b.q.z };
    int total = (NLAT + 1) * (NLON + 1);
    for (int id = 0; id < total; id++) {
        V3 N = sphN[id];
        V3 P = b.p + N * BR;
        bPos[id * 3] = P.x;
        bPos[id * 3 + 1] = P.y;
        bPos[id * 3 + 2] = P.z;
        V3 V = norm(eye - P);
        float nv = dot(N, V);
        if (nv < -0.25f) {
            bCol[id * 3] = 0.0f;
            bCol[id * 3 + 1] = 0.0f;
            bCol[id * 3 + 2] = 0.0f;
            continue;
        }
        V3 base = ballPattern(b, qrot(qc, N));
        V3 dc = lit(P, N, base);
        V3 Rf = N * (2.0f * nv) - V;
        float t = 1.0f - std::max(0.0f, nv);
        float fr = 0.07f + 0.93f * t * t * t * t * t;
        V3 e = envColor(P, Rf);
        V3 c = dc * (1.0f - fr) + e * fr;
        bCol[id * 3] = clamp01(c.x);
        bCol[id * 3 + 1] = clamp01(c.y);
        bCol[id * 3 + 2] = clamp01(c.z);
    }
    glEnableClientState(GL_VERTEX_ARRAY);
    glEnableClientState(GL_COLOR_ARRAY);
    glVertexPointer(3, GL_FLOAT, 0, bPos);
    glColorPointer(3, GL_FLOAT, 0, bCol);
    glDrawElements(GL_TRIANGLES, NLAT * NLON * 6, GL_UNSIGNED_INT, ballIdx);
    glDisableClientState(GL_COLOR_ARRAY);
    glDisableClientState(GL_VERTEX_ARRAY);
}

static void sv(V3 P, V3 C) {
    stPos.push_back(P.x);
    stPos.push_back(P.y);
    stPos.push_back(P.z);
    stCol.push_back(clamp01(C.x));
    stCol.push_back(clamp01(C.y));
    stCol.push_back(clamp01(C.z));
}

static void sTri(V3 a, V3 ca, V3 b, V3 cb, V3 c, V3 cc) {
    sv(a, ca);
    sv(b, cb);
    sv(c, cc);
}

static void sQuad(V3 a, V3 ca, V3 b, V3 cb, V3 c, V3 cc, V3 d, V3 cd) {
    sTri(a, ca, b, cb, c, cc);
    sTri(a, ca, c, cc, d, cd);
}

static void grid(V3 o, V3 u, V3 vv, int nu, int nv, V3 n, V3 base, bool wall) {
    for (int j = 0; j < nv; j++) {
        for (int i = 0; i < nu; i++) {
            V3 P[4];
            V3 C[4];
            P[0] = o + u * ((float)i / nu) + vv * ((float)j / nv);
            P[1] = o + u * ((float)(i + 1) / nu) + vv * ((float)j / nv);
            P[2] = o + u * ((float)(i + 1) / nu) + vv * ((float)(j + 1) / nv);
            P[3] = o + u * ((float)i / nu) + vv * ((float)(j + 1) / nv);
            for (int k = 0; k < 4; k++) C[k] = lit(P[k], n, wall ? wallBase(P[k].y) : base);
            sQuad(P[0], C[0], P[1], C[1], P[2], C[2], P[3], C[3]);
        }
    }
}

static int cells(float length, float step) {
    int n = (int)std::ceil(length / step);
    return n < 1 ? 1 : n;
}

static void buildRoom() {
    const float T = 0.25f;
    int nx = (int)(2 * WALLX / T);
    int nz = (int)(2 * WALLZ / T);
    for (int i = 0; i < nx; i++) {
        for (int j = 0; j < nz; j++) {
            float x0 = -WALLX + i * T;
            float z0 = -WALLZ + j * T;
            V3 base = floorBase(v3(x0 + T * 0.5f, FLOORY, z0 + T * 0.5f));
            float xs[4] = { x0, x0 + T, x0 + T, x0 };
            float zs[4] = { z0, z0, z0 + T, z0 + T };
            V3 P[4];
            V3 C[4];
            for (int k = 0; k < 4; k++) {
                P[k] = v3(xs[k], FLOORY, zs[k]);
                C[k] = lit(P[k], v3(0, 1, 0), base);
            }
            sQuad(P[0], C[0], P[1], C[1], P[2], C[2], P[3], C[3]);
        }
    }
    float hgt = CEILY - FLOORY;
    for (int s = -1; s <= 1; s += 2) {
        grid(v3(s * WALLX, FLOORY, -WALLZ), v3(0, 0, 2 * WALLZ), v3(0, hgt, 0), 32, 17, v3(-(float)s, 0, 0), v3(0, 0, 0), true);
        grid(v3(-WALLX, FLOORY, s * WALLZ), v3(2 * WALLX, 0, 0), v3(0, hgt, 0), 40, 17, v3(0, 0, -(float)s), v3(0, 0, 0), true);
    }
    V3 cc = v3(0.05f, 0.05f, 0.05f);
    sQuad(v3(-WALLX, CEILY, -WALLZ), cc, v3(WALLX, CEILY, -WALLZ), cc, v3(WALLX, CEILY, WALLZ), cc, v3(-WALLX, CEILY, WALLZ), cc);
    V3 wc = v3(0.85f, 0.95f, 1.0f);
    for (int s = -1; s <= 1; s += 2) {
        for (int c = -1; c <= 1; c++) {
            float cx = c * 2.5f;
            float z = s * (WALLZ - 0.005f);
            sQuad(v3(cx - 0.8f, 0.2f, z), wc, v3(cx + 0.8f, 0.2f, z), wc, v3(cx + 0.8f, 1.9f, z), wc, v3(cx - 0.8f, 1.9f, z), wc);
        }
    }
}

static void box(float x0, float y0, float z0, float x1, float y1, float z1, V3 base) {
    float dx = x1 - x0, dy = y1 - y0, dz = z1 - z0;
    grid(v3(x0, y1, z0), v3(dx, 0, 0), v3(0, 0, dz), cells(dx, 0.15f), cells(dz, 0.15f), v3(0, 1, 0), base, false);
    grid(v3(x0, y0, z0), v3(0, dy, 0), v3(0, 0, dz), cells(dy, 0.15f), cells(dz, 0.15f), v3(-1, 0, 0), base, false);
    grid(v3(x1, y0, z0), v3(0, dy, 0), v3(0, 0, dz), cells(dy, 0.15f), cells(dz, 0.15f), v3(1, 0, 0), base, false);
    grid(v3(x0, y0, z0), v3(dx, 0, 0), v3(0, dy, 0), cells(dx, 0.15f), cells(dy, 0.15f), v3(0, 0, -1), base, false);
    grid(v3(x0, y0, z1), v3(dx, 0, 0), v3(0, dy, 0), cells(dx, 0.15f), cells(dy, 0.15f), v3(0, 0, 1), base, false);
}

static void buildTable() {
    float cx = HX + CW;
    float cz = HZ + CW;
    grid(v3(-cx, 0, -cz), v3(2 * cx, 0, 0), v3(0, 0, 2 * cz), 48, 24, v3(0, 1, 0), CLOTH, false);
    V3 blk = v3(0, 0, 0);
    for (int i = 0; i < 6; i++) {
        V3 c = v3(pockets[i].x, 0.003f, pockets[i].z);
        for (int k = 0; k < 24; k++) {
            float a0 = 2.0f * PI * k / 24.0f;
            float a1 = 2.0f * PI * (k + 1) / 24.0f;
            V3 p0 = v3(pockets[i].x + std::cos(a0) * pockets[i].r, 0.003f, pockets[i].z + std::sin(a0) * pockets[i].r);
            V3 p1 = v3(pockets[i].x + std::cos(a1) * pockets[i].r, 0.003f, pockets[i].z + std::sin(a1) * pockets[i].r);
            sTri(c, blk, p0, blk, p1, blk);
        }
    }
    V3 cg = v3(0.03f, 0.30f, 0.10f);
    float cg1 = 0.075f;
    float cg2 = 0.07f;
    box(-HX + cg1, 0, -HZ - CW, -cg2, CH, -HZ, cg);
    box(cg2, 0, -HZ - CW, HX - cg1, CH, -HZ, cg);
    box(-HX + cg1, 0, HZ, -cg2, CH, HZ + CW, cg);
    box(cg2, 0, HZ, HX - cg1, CH, HZ + CW, cg);
    box(-HX - CW, 0, -HZ + cg1, -HX, CH, HZ - cg1, cg);
    box(HX, 0, -HZ + cg1, HX + CW, CH, HZ - cg1, cg);
    box(-RX, -0.15f, -RZ, RX, RTOP, -cz, RAILC);
    box(-RX, -0.15f, cz, RX, RTOP, RZ, RAILC);
    box(-RX, -0.15f, -cz, -cx, RTOP, cz, RAILC);
    box(cx, -0.15f, -cz, RX, RTOP, cz, RAILC);
    V3 dw = v3(0.22f, 0.11f, 0.05f);
    box(-RX + 0.04f, -0.40f, -RZ + 0.04f, RX - 0.04f, -0.15f, RZ - 0.04f, dw);
    float lx0 = RX - 0.04f - 0.14f;
    float lz0 = RZ - 0.04f - 0.14f;
    box(-RX + 0.04f, FLOORY, -RZ + 0.04f, -lx0, -0.40f, -lz0, dw);
    box(lx0, FLOORY, -RZ + 0.04f, RX - 0.04f, -0.40f, -lz0, dw);
    box(-RX + 0.04f, FLOORY, lz0, -lx0, -0.40f, RZ - 0.04f, dw);
    box(lx0, FLOORY, lz0, RX - 0.04f, -0.40f, RZ - 0.04f, dw);
}

static void buildLamps() {
    V3 em = v3(1.0f, 0.96f, 0.82f);
    for (int i = 0; i < 2; i++) {
        V3 L = lampPos[i];
        V3 c = v3(L.x, L.y - 0.002f, L.z);
        for (int k = 0; k < 32; k++) {
            float a0 = 2.0f * PI * k / 32.0f;
            float a1 = 2.0f * PI * (k + 1) / 32.0f;
            V3 p0 = v3(L.x + std::cos(a0) * LAMPR, L.y - 0.002f, L.z + std::sin(a0) * LAMPR);
            V3 p1 = v3(L.x + std::cos(a1) * LAMPR, L.y - 0.002f, L.z + std::sin(a1) * LAMPR);
            sTri(c, em, p0, em, p1, em);
        }
        for (int k = 0; k < 32; k++) {
            float a0 = 2.0f * PI * k / 32.0f;
            float a1 = 2.0f * PI * (k + 1) / 32.0f;
            float s0 = 0.5f + 0.5f * std::cos(a0 - 0.8f);
            float s1 = 0.5f + 0.5f * std::cos(a1 - 0.8f);
            V3 c0 = v3(0.03f + 0.07f * s0, 0.18f + 0.22f * s0, 0.08f + 0.10f * s0);
            V3 c1 = v3(0.03f + 0.07f * s1, 0.18f + 0.22f * s1, 0.08f + 0.10f * s1);
            V3 b0 = v3(L.x + std::cos(a0) * (LAMPR + 0.03f), L.y, L.z + std::sin(a0) * (LAMPR + 0.03f));
            V3 b1 = v3(L.x + std::cos(a1) * (LAMPR + 0.03f), L.y, L.z + std::sin(a1) * (LAMPR + 0.03f));
            V3 t0 = v3(L.x + std::cos(a0) * 0.06f, L.y + 0.22f, L.z + std::sin(a0) * 0.06f);
            V3 t1 = v3(L.x + std::cos(a1) * 0.06f, L.y + 0.22f, L.z + std::sin(a1) * 0.06f);
            sQuad(b0, c0, b1, c1, t1, c1, t0, c0);
        }
    }
}

static void drawStatic() {
    glEnableClientState(GL_VERTEX_ARRAY);
    glEnableClientState(GL_COLOR_ARRAY);
    glVertexPointer(3, GL_FLOAT, 0, stPos.data());
    glColorPointer(3, GL_FLOAT, 0, stCol.data());
    glDrawArrays(GL_TRIANGLES, 0, (int)(stPos.size() / 3));
    glDisableClientState(GL_COLOR_ARRAY);
    glDisableClientState(GL_VERTEX_ARRAY);
    glColor3f(0.05f, 0.05f, 0.05f);
    glBegin(GL_LINES);
    for (int i = 0; i < 2; i++) {
        glVertex3f(lampPos[i].x, lampPos[i].y + 0.22f, lampPos[i].z);
        glVertex3f(lampPos[i].x, CEILY, lampPos[i].z);
    }
    glEnd();
}

static void buildCue() {
    cuePos.clear();
    cueCol.clear();
    Ball& c = balls[0];
    V3 d = v3(std::cos(aimA), 0.0f, std::sin(aimA));
    V3 rt = v3(-d.z, 0.0f, d.x);
    V3 off = rt * (spinX * 0.6f * BR) + v3(0, 1, 0) * (spinY * 0.6f * BR);
    float oh = std::sqrt(std::max(0.0f, BR * BR - dot(off, off)));
    V3 contact = c.p + off - d * oh;
    float pull = 0.03f + power * 0.25f;
    V3 tip = contact - d * pull;
    float el = 0.10f;
    V3 axis = d * (-std::cos(el)) + v3(0, 1, 0) * std::sin(el);
    V3 a1 = rt;
    V3 a2 = norm(cross(axis, rt));
    const int NSEG = 29;
    const int NSID = 12;
    const float segLen = 0.05f;
    for (int s = 0; s < NSEG; s++) {
        float s0 = s * segLen;
        float s1 = (s + 1) * segLen;
        float r0 = 0.0065f + 0.0070f * (s0 / 1.45f);
        float r1 = 0.0065f + 0.0070f * (s1 / 1.45f);
        float mid = 0.5f * (s0 + s1);
        V3 col;
        if (mid < 0.015f) col = v3(0.30f, 0.50f, 0.90f);
        else if (mid < 0.045f) col = v3(0.92f, 0.92f, 0.90f);
        else if (mid < 0.75f) col = v3(0.86f, 0.70f, 0.45f);
        else if (mid < 0.80f) col = v3(0.15f, 0.10f, 0.08f);
        else col = v3(0.25f, 0.12f, 0.06f);
        for (int j = 0; j < NSID; j++) {
            float ang0 = 2.0f * PI * j / NSID;
            float ang1 = 2.0f * PI * (j + 1) / NSID;
            V3 n0 = a1 * std::cos(ang0) + a2 * std::sin(ang0);
            V3 n1 = a1 * std::cos(ang1) + a2 * std::sin(ang1);
            V3 P[4] = { tip + axis * s0 + n0 * r0, tip + axis * s1 + n0 * r1, tip + axis * s1 + n1 * r1, tip + axis * s0 + n1 * r0 };
            V3 N[4] = { n0, n0, n1, n1 };
            int ord[6] = { 0, 1, 2, 0, 2, 3 };
            for (int k = 0; k < 6; k++) {
                V3 pp = P[ord[k]];
                V3 cc = lit(pp, N[ord[k]], col);
                cuePos.push_back(pp.x);
                cuePos.push_back(pp.y);
                cuePos.push_back(pp.z);
                cueCol.push_back(clamp01(cc.x));
                cueCol.push_back(clamp01(cc.y));
                cueCol.push_back(clamp01(cc.z));
            }
        }
    }
}

static void drawCue() {
    glEnableClientState(GL_VERTEX_ARRAY);
    glEnableClientState(GL_COLOR_ARRAY);
    glVertexPointer(3, GL_FLOAT, 0, cuePos.data());
    glColorPointer(3, GL_FLOAT, 0, cueCol.data());
    glDrawArrays(GL_TRIANGLES, 0, (int)(cuePos.size() / 3));
    glDisableClientState(GL_COLOR_ARRAY);
    glDisableClientState(GL_VERTEX_ARRAY);
}

static void buildShadowGeom() {
    shP.clear();
    shI.clear();
    for (size_t k = 0; k < balls.size(); k++) {
        const Ball& b = balls[k];
        if (b.in) continue;
        unsigned int base = (unsigned int)(shP.size() / 3);
        for (int i = 0; i <= SLAT; i++) {
            for (int j = 0; j <= SLON; j++) {
                float* q = shSph[i * (SLON + 1) + j];
                shP.push_back(b.p.x + q[0] * BR);
                shP.push_back(b.p.y + q[1] * BR);
                shP.push_back(b.p.z + q[2] * BR);
            }
        }
        for (int i = 0; i < SLAT; i++) {
            for (int j = 0; j < SLON; j++) {
                unsigned int a = base + i * (SLON + 1) + j;
                unsigned int bb = a + 1;
                unsigned int c = a + (SLON + 1);
                unsigned int d = c + 1;
                shI.push_back(a); shI.push_back(c); shI.push_back(d);
                shI.push_back(a); shI.push_back(d); shI.push_back(bb);
            }
        }
    }
}

static void drawShadows(bool cueVisible) {
    glEnable(GL_BLEND);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);
    glDepthMask(GL_FALSE);
    glEnable(GL_STENCIL_TEST);
    glStencilFunc(GL_EQUAL, 0, 0xFF);
    glStencilOp(GL_KEEP, GL_KEEP, GL_INCR);
    double cx = HX + CW;
    double cz = HZ + CW;
    double e0[4] = { 1.0, 0.0, 0.0, cx };
    double e1[4] = { -1.0, 0.0, 0.0, cx };
    double e2[4] = { 0.0, 0.0, 1.0, cz };
    double e3[4] = { 0.0, 0.0, -1.0, cz };
    glClipPlane(GL_CLIP_PLANE0, e0);
    glClipPlane(GL_CLIP_PLANE1, e1);
    glClipPlane(GL_CLIP_PLANE2, e2);
    glClipPlane(GL_CLIP_PLANE3, e3);
    glEnable(GL_CLIP_PLANE0);
    glEnable(GL_CLIP_PLANE1);
    glEnable(GL_CLIP_PLANE2);
    glEnable(GL_CLIP_PLANE3);
    glEnableClientState(GL_VERTEX_ARRAY);
    glDisableClientState(GL_COLOR_ARRAY);
    const int NS = 10;
    for (int l = 0; l < 2; l++) {
        for (int k = 0; k < NS; k++) {
            float rr = LAMPR * std::sqrt((k + 0.5f) / NS);
            float th = k * 2.39996323f;
            float lx = lampPos[l].x + rr * std::cos(th);
            float lz = lampPos[l].z + rr * std::sin(th);
            float ly = LAMPY;
            float m[16] = { ly, 0, 0, 0, -lx, 0, -lz, -1, 0, 0, ly, 0, 0, 0, 0, ly };
            glClear(GL_STENCIL_BUFFER_BIT);
            glPushMatrix();
            glTranslatef(0.0f, 0.0005f, 0.0f);
            glMultMatrixf(m);
            glColor4f(0.0f, 0.0f, 0.0f, 0.073f);
            if (!shI.empty()) {
                glVertexPointer(3, GL_FLOAT, 0, shP.data());
                glDrawElements(GL_TRIANGLES, (int)shI.size(), GL_UNSIGNED_INT, shI.data());
            }
            if (cueVisible) {
                glVertexPointer(3, GL_FLOAT, 0, cuePos.data());
                glDrawArrays(GL_TRIANGLES, 0, (int)(cuePos.size() / 3));
            }
            glPopMatrix();
        }
    }
    glDisableClientState(GL_VERTEX_ARRAY);
    glDisable(GL_CLIP_PLANE0);
    glDisable(GL_CLIP_PLANE1);
    glDisable(GL_CLIP_PLANE2);
    glDisable(GL_CLIP_PLANE3);
    glDisable(GL_STENCIL_TEST);
    glDepthMask(GL_TRUE);
    glDisable(GL_BLEND);
}

static void drawAimGuide() {
    Ball& c = balls[0];
    V3 d = v3(std::cos(aimA), 0.0f, std::sin(aimA));
    float tmax = 3.0f;
    if (d.x > 1e-6f) tmax = std::min(tmax, (HX - BR - c.p.x) / d.x);
    if (d.x < -1e-6f) tmax = std::min(tmax, (-HX + BR - c.p.x) / d.x);
    if (d.z > 1e-6f) tmax = std::min(tmax, (HZ - BR - c.p.z) / d.z);
    if (d.z < -1e-6f) tmax = std::min(tmax, (-HZ + BR - c.p.z) / d.z);
    for (size_t i = 1; i < balls.size(); i++) {
        if (balls[i].in) continue;
        float px = balls[i].p.x - c.p.x;
        float pz = balls[i].p.z - c.p.z;
        float proj = px * d.x + pz * d.z;
        if (proj <= 0.0f) continue;
        float perp2 = px * px + pz * pz - proj * proj;
        if (perp2 >= 4.0f * BR * BR) continue;
        float t = proj - std::sqrt(4.0f * BR * BR - perp2);
        if (t > 0.0f && t < tmax) tmax = t;
    }
    if (tmax < 0.0f) tmax = 0.0f;
    V3 e = c.p + d * tmax;
    glEnable(GL_BLEND);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);
    glLineWidth(2.0f);
    glColor4f(1.0f, 1.0f, 1.0f, 0.7f);
    glBegin(GL_LINES);
    glVertex3f(c.p.x, BR, c.p.z);
    glVertex3f(e.x, BR, e.z);
    glEnd();
    glBegin(GL_LINE_LOOP);
    for (int k = 0; k < 32; k++) {
        float a = 2.0f * PI * k / 32.0f;
        glVertex3f(e.x + std::cos(a) * BR, BR, e.z + std::sin(a) * BR);
    }
    glEnd();
    glDisable(GL_BLEND);
}

static void drawHud(int fw, int fh) {
    glDisable(GL_DEPTH_TEST);
    glMatrixMode(GL_PROJECTION);
    glLoadIdentity();
    glOrtho(0, fw, fh, 0, -1, 1);
    glMatrixMode(GL_MODELVIEW);
    glLoadIdentity();
    glEnable(GL_BLEND);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);
    float s = fh / 720.0f;
    float bw = 300.0f * s;
    float bh = 16.0f * s;
    float x0 = fw * 0.5f - bw * 0.5f;
    float y0 = fh - 40.0f * s;
    glColor4f(0.0f, 0.0f, 0.0f, 0.6f);
    glBegin(GL_QUADS);
    glVertex2f(x0 - 3, y0 - 3);
    glVertex2f(x0 + bw + 3, y0 - 3);
    glVertex2f(x0 + bw + 3, y0 + bh + 3);
    glVertex2f(x0 - 3, y0 + bh + 3);
    glEnd();
    glColor4f(power, 1.0f - power, 0.1f, 1.0f);
    glBegin(GL_QUADS);
    glVertex2f(x0, y0);
    glVertex2f(x0 + bw * power, y0);
    glVertex2f(x0 + bw * power, y0 + bh);
    glVertex2f(x0, y0 + bh);
    glEnd();
    float cx = 80.0f * s;
    float cy = fh - 80.0f * s;
    float rad = 50.0f * s;
    glColor4f(0.0f, 0.0f, 0.0f, 0.5f);
    glBegin(GL_TRIANGLE_FAN);
    glVertex2f(cx, cy);
    for (int k = 0; k <= 40; k++) {
        float a = 2.0f * PI * k / 40.0f;
        glVertex2f(cx + std::cos(a) * (rad + 4), cy + std::sin(a) * (rad + 4));
    }
    glEnd();
    glColor4f(0.95f, 0.95f, 0.92f, 1.0f);
    glBegin(GL_TRIANGLE_FAN);
    glVertex2f(cx, cy);
    for (int k = 0; k <= 40; k++) {
        float a = 2.0f * PI * k / 40.0f;
        glVertex2f(cx + std::cos(a) * rad, cy + std::sin(a) * rad);
    }
    glEnd();
    glColor4f(0.3f, 0.3f, 0.3f, 1.0f);
    glBegin(GL_LINES);
    glVertex2f(cx - rad, cy);
    glVertex2f(cx + rad, cy);
    glVertex2f(cx, cy - rad);
    glVertex2f(cx, cy + rad);
    glEnd();
    float dx = cx + spinX * rad * 0.9f;
    float dy = cy - spinY * rad * 0.9f;
    glColor4f(0.85f, 0.05f, 0.05f, 1.0f);
    glBegin(GL_TRIANGLE_FAN);
    glVertex2f(dx, dy);
    for (int k = 0; k <= 20; k++) {
        float a = 2.0f * PI * k / 20.0f;
        glVertex2f(dx + std::cos(a) * 6.0f * s, dy + std::sin(a) * 6.0f * s);
    }
    glEnd();
    glDisable(GL_BLEND);
    glEnable(GL_DEPTH_TEST);
}

static void applyView(int fw, int fh, V3& eye) {
    float asp = fw / (float)std::max(fh, 1);
    float zn = 0.02f;
    float top = zn * std::tan(26.0f * PI / 180.0f);
    glMatrixMode(GL_PROJECTION);
    glLoadIdentity();
    glFrustum(-top * asp, top * asp, -top, top, zn, 40.0);
    glMatrixMode(GL_MODELVIEW);
    glLoadIdentity();
    V3 target;
    float yaw;
    if (freeCam) {
        target = v3(0.0f, 0.0f, 0.0f);
        yaw = camYaw;
    }
    else {
        target = balls[0].p;
        target.y = BR;
        yaw = aimA + PI;
    }
    float pmax = std::asin(std::min(1.0f, (CEILY - 0.2f - target.y) / camDist));
    float pitch = std::min(camPitch, pmax);
    eye = target + v3(std::cos(pitch) * std::cos(yaw), std::sin(pitch), std::cos(pitch) * std::sin(yaw)) * camDist;
    V3 f = norm(target - eye);
    V3 sx = norm(cross(f, v3(0, 1, 0)));
    V3 u = cross(sx, f);
    float m[16] = { sx.x, u.x, -f.x, 0, sx.y, u.y, -f.y, 0, sx.z, u.z, -f.z, 0, 0, 0, 0, 1 };
    glMultMatrixf(m);
    glTranslatef(-eye.x, -eye.y, -eye.z);
}

static void render(GLFWwindow* win, bool cueVisible) {
    int fw, fh;
    glfwGetFramebufferSize(win, &fw, &fh);
    glViewport(0, 0, fw, fh);
    glClearColor(0.02f, 0.02f, 0.03f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT | GL_STENCIL_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LEQUAL);
    V3 eye;
    applyView(fw, fh, eye);
    drawStatic();
    if (cueVisible) buildCue();
    buildShadowGeom();
    drawShadows(cueVisible);
    for (size_t i = 0; i < balls.size(); i++) {
        if (balls[i].in && balls[i].p.y < -0.1f) continue;
        drawBall(balls[i], eye);
    }
    if (cueVisible) {
        drawCue();
        drawAimGuide();
    }
    drawHud(fw, fh);
}