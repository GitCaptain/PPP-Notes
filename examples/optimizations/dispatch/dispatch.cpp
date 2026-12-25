// Scalar dispatch of one pair at a time; the SIMD variant scans eight candidate keys.
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <immintrin.h>
#include <time.h>
#include <vector>

struct Obj { uint32_t payload, tag; };
struct Input { Obj a, b; };
using Fn = int (*)(const Obj *, const Obj *);
#include "generated.h"

constexpr unsigned count = 65536;
constexpr auto miss = handlers[0];
static Input inputs[count];

[[noreturn]] static void fail(const char *reason) {
    std::fprintf(stderr, "%s\n", reason);
    std::exit(1);
}

static uint64_t now() {
    timespec t;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &t)) fail("clock_gettime");
    return uint64_t(t.tv_sec) * 1000000000 + t.tv_nsec;
}

struct Random {
    uint32_t state;
    uint32_t next() {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        return state;
    }
};

struct Entry { uint32_t key = UINT32_MAX; Fn target = miss; };
struct Data {
    unsigned width, h, shift;
    uint32_t multiplier;
    alignas(32) uint32_t keys[64];
    Fn targets[65];
    std::vector<Fn> dense;
    std::vector<int32_t> deltas;
    std::vector<uint8_t> ids;
    std::vector<uint64_t> present;
    std::vector<Entry> flat, perfect;

    unsigned bucket(uint32_t key) const {
        return (key * 2654435769u) >> (32 - __builtin_ctz(2 * h));
    }
    unsigned slot(uint32_t key) const { return (key * multiplier) >> shift; }

    Data(unsigned w, unsigned exact) : width(w), h(exact), dense(w*w, miss),
        deltas(w*w), ids(w*w), present((w*w + 63) / 64), flat(2*h) {
        Random rng{349219};
        std::fill_n(keys, 64, UINT32_MAX);
        targets[0] = miss;
        for (unsigned i = 0; i < h; ++i) {
            uint32_t k;
            if (w == 3) k = 5 + 2*i;
            else if (w == 8) k = 5 + 16*i;
            else if (i < 2) k = i == 0 ? 157 : 8043;
            else do { k = rng.next() % (w*w); } while (ids[k]);
            keys[i] = k;
            dense[k] = targets[i+1] = handlers[i+1];
            ids[k] = i+1;
            present[k/64] |= UINT64_C(1) << (k%64);
            auto j = bucket(k);
            while (flat[j].key != UINT32_MAX) j = (j+1) & (2*h-1);
            flat[j] = {k, dense[k]};
        }
        for (unsigned k = 0; k < w*w; ++k) {
            intptr_t delta = intptr_t(dense[k]) - intptr_t(handlers[1]);
            if (delta < INT32_MIN || delta > INT32_MAX) fail("delta overflow");
            deltas[k] = int32_t(delta);
        }
        // Static key set. Find an injective placement, then verify the key at runtime.
        for (unsigned capacity = 2*h; capacity <= 8*h; capacity *= 2) {
            shift = 32 - __builtin_ctz(capacity);
            for (int attempt = 0; attempt < 20000; ++attempt) {
                multiplier = rng.next() | 1u;
                perfect.assign(capacity, Entry{});
                unsigned i = 0;
                for (; i < h; ++i) {
                    auto &p = perfect[slot(keys[i])];
                    if (p.key != UINT32_MAX) break;
                    p = {keys[i], targets[i+1]};
                }
                if (i == h) return;
            }
        }
        fail("no injective multiplier in search budget");
    }
};

static Fn dense(const Data &d, unsigned k) { return d.dense[k]; }
static Fn delta(const Data &d, unsigned k) { return Fn(uintptr_t(handlers[1]) + d.deltas[k]); }
static Fn ids(const Data &d, unsigned k) { return d.targets[d.ids[k]]; }
static Fn linear(const Data &d, unsigned k) {
    for (unsigned i = 0; i < d.h; ++i)
        if (d.keys[i] == k) return d.targets[i+1];
    return miss;
}
static Fn simd(const Data &d, unsigned k) {
    auto key = _mm256_set1_epi32(k);
    for (unsigned i = 0; i < d.h; i += 8) {
        auto block = _mm256_load_si256(reinterpret_cast<const __m256i *>(d.keys+i));
        unsigned mask = _mm256_movemask_ps(_mm256_castsi256_ps(_mm256_cmpeq_epi32(block, key)));
        if (mask) return d.targets[i+1+__builtin_ctz(mask)];
    }
    return miss;
}
static Fn bitmap(const Data &d, unsigned k) {
    if (!(d.present[k/64] & (UINT64_C(1) << (k%64)))) return miss;
    return simd(d, k);
}
static Fn hash(const Data &d, unsigned k) {
    unsigned j = d.bucket(k);
    while (d.flat[j].key != k) {
        if (d.flat[j].key == UINT32_MAX) return miss;
        j = (j+1) & (2*d.h-1);
    }
    return d.flat[j].target;
}
static Fn guard(const Data &d, unsigned k) {
    return __builtin_expect(k == d.keys[0], 1) ? handlers[1] : hash(d, k);
}
static Fn single(const Data &d, unsigned k) {
    auto &p = d.perfect[d.slot(k)];
    return p.key == k ? p.target : miss;
}
static Fn single_hint(const Data &d, unsigned k) {
    auto &p = d.perfect[d.slot(k)];
    Fn hit = p.target;
    return __builtin_unpredictable(p.key == k) ? hit : miss;
}

template<int64_t (*Eval)(uint32_t), int64_t Scale, bool Hint>
static Fn polynomial(const Data &, unsigned k) {
    auto value = Eval(k);
    auto addr = uintptr_t(handlers[1]) + uintptr_t(value) / Scale;
    if constexpr (Hint) return __builtin_unpredictable(value < 0) ? miss : Fn(addr);
    return value < 0 ? miss : Fn(addr);
}

template<unsigned N> static Fn comparisons(const Data &, unsigned k) {
    if constexpr (N == 9) return k == 5 ? handlers[1] : k == 7 ? handlers[2] : miss;
    if constexpr (N == 64) return k == 5 ? handlers[1] : k == 21 ? handlers[2] :
                               k == 37 ? handlers[3] : k == 53 ? handlers[4] : miss;
    return k == 157 ? handlers[1] : k == 8043 ? handlers[2] : miss;
}

using Select = Fn (*)(const Data &, unsigned);
using Batch = uint64_t (*)(const Data &);
template<Select pick, bool call> __attribute__((noinline)) uint64_t batch(const Data &d) {
    uint64_t sum = 0;
    for (const auto &q : inputs) {
        Fn f = pick(d, q.a.tag * d.width + q.b.tag);
        if constexpr (call) sum += f(&q.a, &q.b);
        else sum += uintptr_t(f);
    }
    return sum;
}
struct Method { const char *name; size_t bytes; Select select; Batch lookup, call; };

template<Select pick> static Method method(const char *name, size_t bytes) {
    return {name, bytes, pick, batch<pick,false>, batch<pick,true>};
}

template<unsigned N, int64_t (*Eval)(uint32_t), int64_t Scale>
static void add_poly(std::vector<Method> &m) {
    m.push_back(method<polynomial<Eval,Scale,false>>("poly", 0));
    m.push_back(method<polynomial<Eval,Scale,true>>("poly_hint", 0));
    m.push_back(method<comparisons<N>>("cmp", 0));
}

static std::vector<Method> methods(const Data &d) {
    const size_t n = d.dense.size(), h = d.h;
    const auto padded = ((h+7)/8)*32 + h*sizeof(Fn);
    std::vector<Method> m = {
        method<dense>("dense", n*sizeof(Fn)), method<delta>("delta", n*4),
        method<ids>("ids", n+(h+1)*sizeof(Fn)), method<linear>("linear", h*(4+sizeof(Fn))),
        method<simd>("simd", padded), method<bitmap>("bitmap", padded+d.present.size()*8),
        method<hash>("hash", d.flat.size()*sizeof(Entry)), method<guard>("guard", d.flat.size()*sizeof(Entry)+4),
        method<single>("single", d.perfect.size()*sizeof(Entry)),
        method<single_hint>("single_hint", d.perfect.size()*sizeof(Entry))
    };
    if (n==9) add_poly<9,poly9,scale9>(m);
    if (n==64) add_poly<64,poly64,scale64>(m);
    if (n==10000 && h==2) add_poly<10000,poly10000,scale10000>(m);
    return m;
}

// Validate every key, including every miss, outside measurement.
static void verify(const Data &d, const std::vector<Method> &m) {
    for (unsigned j = 0; j <= 64; ++j) {
        if (handlers[j](nullptr,nullptr) != int(j)) fail("handler result");
        if (j && intptr_t(handlers[j])-intptr_t(handlers[1]) != offsets[j-1]) fail("handler placement");
    }
    for (unsigned k=0; k<d.dense.size(); ++k) {
        auto i = std::find(d.keys, d.keys+d.h, k);
        Fn expected = i==d.keys+d.h ? miss : handlers[1+(i-d.keys)];
        for (auto v : m) if (v.select(d,k)!=expected) {
            std::fprintf(stderr, "%s: key %u\n", v.name,k);
            fail("wrong function address");
        }
    }
}

static void fill(const Data &d, const char *profile, unsigned seed) {
    bool hot = !std::strcmp(profile,"hot90"), grouped = !std::strcmp(profile,"blocks50");
    unsigned hits = !std::strcmp(profile,"d95") ? 5 : hot ? 95 : 50;
    Random rng{seed};
    for (auto &q : inputs) {
        unsigned k, r = rng.next()%100;
        if (hot && r<90) k=d.keys[0];
        else if (r<hits) k=d.keys[hot+rng.next()%(d.h-hot)];
        else do { k=rng.next()%d.dense.size(); } while (d.ids[k]);
        q = {{0,k/d.width},{0,k%d.width}};
    }
    if (grouped) std::stable_sort(inputs, inputs+count, [&](const Input &x, const Input &y){
        return d.ids[x.a.tag*d.width+x.b.tag] < d.ids[y.a.tag*d.width+y.b.tag];
    });
}

int main(int argc, char **argv) {
    if (argc<4) fail("expected width exact check | width exact profile seed stage ms algorithms...");
    const unsigned w=std::atoi(argv[1]), h=std::atoi(argv[2]);
    if (!((w==3 && h==2) || (w==8 && h==4) ||
          ((w==100 || w==1024) && h>=2 && h<=64 && !(h&(h-1))))) fail("unsupported domain");
    Data d(w,h);
    auto m = methods(d);
    if (!std::strcmp(argv[3],"check")) {
        verify(d,m);
        return 0;
    }
    if (argc<8) fail("missing stage, duration or algorithms");
    unsigned seed=std::strtoul(argv[4],nullptr,10);
    bool call = !std::strcmp(argv[5],"call");
    int ms=std::atoi(argv[6]);
    if (!seed || ms<=0 || (!call && std::strcmp(argv[5],"lookup"))) fail("invalid measurement");
    if (std::strcmp(argv[3],"d95") && std::strcmp(argv[3],"d50") &&
        std::strcmp(argv[3],"hot90") && std::strcmp(argv[3],"blocks50")) fail("unknown profile");
    fill(d,argv[3],seed);
    uint64_t ref=0, defaults=0, hot=0, trace=0;
    for (const auto &q:inputs) {
        unsigned key=q.a.tag*w+q.b.tag;
        unsigned id=d.ids[key];
        ref += call ? id : uintptr_t(handlers[id]);
        defaults += id==0;
        hot += id==1;
        trace = trace*1000003+key;
    }
    for (int i=7;i<argc;++i) {
        auto it=std::find_if(m.begin(),m.end(),[&](Method v){return !std::strcmp(v.name,argv[i]);});
        if (it==m.end()) fail("unknown or inapplicable algorithm");
        Batch run=call ? it->call : it->lookup;
        for (bool warmup : {true,false}) {
            int duration = warmup ? std::min(ms,50) : ms;
            uint64_t start=now(), elapsed, batches=0;
            do {
                __atomic_signal_fence(__ATOMIC_SEQ_CST);
                if (run(d)!=ref) fail("batch checksum mismatch");
                ++batches;
                elapsed=now()-start;
            } while (elapsed<uint64_t(duration)*1000000);
            if (!warmup) {
                std::printf("%s,%zu,%lu,%lu,%lu,%lu,%lu\n",it->name,it->bytes,batches*count,elapsed,trace,defaults,hot);
                std::fflush(stdout);
            }
        }
    }
}
