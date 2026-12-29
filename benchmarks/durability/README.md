# Reproducible CPU smoke benchmark

After installing the media extra and provisioning models:

```sh
python benchmarks/durability/run.py /tmp/ariadne-benchmark-new
```

The destination must not exist. The script generates four deterministic image
fixtures and two short videos, creates a development identity, runs the complete
SDK, and writes `report.json` plus original/exported/transformed media.
Development private keys stay in the output directory; do not publish that
whole directory. Share only the report and selected media/receipts.

The matrix includes JPEG quality 75/50, half-size resize, 10%/25% center crop,
negative controls, H.264 CRF 28 recompression, processing time, image PSNR and
peak process RSS. All outputs must pass original watermark and C2PA read-back.
Transformation failures are recorded, not hidden. Video checks sample frames;
no claim is made about all frames after third-party transformation.

This small synthetic dataset is smoke evidence, not a calibrated FPR/FNR or an
adversarial evaluation. It does not establish statutory durability. Extend it
with representative content and transformations from the adopting product.
See [release evidence](../../docs/validation/0.2.0a0.md).

## Shifted, thin and blank marked windows

```sh
python benchmarks/durability/video_cases.py /tmp/ariadne-video-cases-new --profiles economy_5s
```

One procedural 12-second 720p scene per profile is exported and then copied
with frame-rate changes, start trims, 360p at a low bit rate and moved
keyframes. A second part exports 6-second scenes with a black start or a fade
in. The destination must not exist; it also holds a development private key.
Every case is one observation, not a rate.

Observed on 2026-12-29, one random ID per profile for the copies:

| Profile | Copies with the correct ID | Exports with a black start or fade |
|---|---|---|
| Economy 5s | 15 of 17 | 10 of 11 |
| Economy 2s | 17 of 17 | 10 of 11 |
| Resilient | 17 of 17 | 11 of 11 |

No copy gave another ID. Economy 5s lost the ID after re-encoding with the
first 2.6 or 4.1 seconds removed, and the check answered `not_found`: a
complete search of a marked file can still be negative. A second Economy 5s
export with another ID also lost it at 0.1 seconds.

The two refused exports had 1 second (Economy 5s) and 0.5 seconds (Economy 2s)
of black at the start. The read-back found too few marked windows and nothing
was published. Sixteen further exports of the same two cases with other IDs
all passed, so the result depends on the ID. All fade-ins were exported.
