# multicam: graded, speaker-following edits from event footage

Scripts used to turn the A023 (Blackmagic Pocket 6K, BMD Film Gen 5 log) stage
camera and the C0386 (Sony) audience camera into a 16:9 edit where a virtual
camera follows whoever is talking.

| Step | Script | What it does |
|------|--------|--------------|
| 1 | `drive_range_proxy.py` | Serves link-shared Google Drive files to ffmpeg as seekable local HTTP using small parallel range requests (Drive refuses plain downloads of very large shared files). |
| 2 | `make_bmd_lut.py` | Builds a 3D LUT: BMD Film Gen 5 + Blackmagic Wide Gamut to Rec.709 with a filmic tone curve, exposure, white balance and saturation trims. |
| 3 | `sync_audio.py` | Finds where one camera's recording sits inside another by audio cross-correlation, with drift estimate. |
| 4 | `analyze_speakers.py` | Person detection, pose and face landmarks (MediaPipe) per sampled frame: head position and size, mouth openness, hand-to-mouth distance (raised handheld mic). |
| 5 | `plan_camera.py` | Picks the active speaker with hysteresis and plans an operator-style camera path: still holds inside a dead zone, eased pans with a slight zoom-out, two-shot during quick exchanges. |
| 6 | `render_follow.py` | Applies the LUT, crops each frame with a sub-pixel warp along the path, upscales and encodes in parallel chunks. |

Grade used for A023:

```
python make_bmd_lut.py -o grade_a023.cube --exposure 0.5 --contrast 1.4 \
    --saturation 1.1 --tint -0.05 --warmth -0.02 --black -0.007
```

Python deps: `numpy scipy opencv-python-headless colour-science mediapipe`
(MediaPipe also needs `libegl1 libgles2` on Linux). Models: MediaPipe
`efficientdet_lite2.tflite`, `pose_landmarker_full.task`, `face_landmarker.task`.
