/* C99 streaming equivalent of DemodCore's FIR stages and output NCO.
 * Taps are interleaved complex float32, in forward (not reversed) order.
 * Caller supplies zeroed history, one ring per stage, and preserves state.
 * Build: cc -O2 -shared -fPIC b9_core.c -lm -o /tmp/trackr-core.dylib
 */
#include <math.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint64_t count;
    float *history;
    size_t length;
    unsigned factor;
} trackr_stage;

size_t trackr_stage_process(trackr_stage *s, const float *input, size_t n,
                            float *output, const float *taps, double rotation)
{
    size_t written = 0;
    for (size_t i = 0; i < n; ++i) {
        size_t pos = (size_t)(s->count % s->length);
        s->history[2 * pos] = input[2 * i];
        s->history[2 * pos + 1] = input[2 * i + 1];
        if (s->count % s->factor == 0) {
            double re = 0.0, im = 0.0;
            for (size_t k = 0; k < s->length; ++k) {
                size_t j = (pos + s->length - k) % s->length;
                double xr = s->history[2*j], xi = s->history[2*j+1];
                double tr = taps[2*k], ti = taps[2*k+1];
                re += xr*tr - xi*ti;
                im += xr*ti + xi*tr;
            }
            double angle = rotation * (double)(s->count / s->factor);
            double cs = cos(angle), sn = sin(angle);
            output[2*written] = (float)(re*cs - im*sn);
            output[2*written+1] = (float)(re*sn + im*cs);
            ++written;
        }
        ++s->count;
    }
    return written;
}
