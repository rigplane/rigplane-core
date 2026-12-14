/* Portable complex mixer and FIR decimator; interleaved CF32 input and output. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    double phase;
    uint64_t samples;
    double re[33], im[33];
} core_state;

size_t trackr_core(core_state *s, const float *in, size_t n, float *out,
                   const double *taps, unsigned decimation, double step)
{
    size_t written = 0;
    const double tau = 6.283185307179586476925286766559;
    for (size_t i = 0; i < n; i++) {
        const size_t pos = (size_t)(s->samples % 33);
        const double cs = cos(s->phase), sn = sin(s->phase);
        s->re[pos] = in[2*i]*cs - in[2*i+1]*sn;
        s->im[pos] = in[2*i]*sn + in[2*i+1]*cs;
        if (s->samples % decimation == 0) {
            double r = 0, q = 0;
            for (size_t k = 0; k < 33; k++) {
                size_t j = (pos + 33 - k) % 33;
                r += taps[k] * s->re[j];
                q += taps[k] * s->im[j];
            }
            out[2*written] = (float)r;
            out[2*written+1] = (float)q;
            written++;
        }
        s->samples++;
        s->phase += step;
        if (s->phase > tau || s->phase < -tau) s->phase = fmod(s->phase, tau);
    }
    return written;
}
