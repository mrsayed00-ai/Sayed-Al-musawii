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
| 6 | `render_follow.py` | Applies the grade (LUT or ffmpeg filter), crops each frame with a sub-pixel warp along the path, upscales and encodes in parallel chunks. |
| 7 | `make_edl.py` | Two-camera edit decisions: audience camera when someone in the audience speaks into a mic (and its virtual camera follows them), short audience cutaways at pauses, minimum shot length. |
| 8 | `render_multicam.py` | Renders the EDL: each shot from its own camera, grade and path, with the stage audio continuous underneath. |
| - | `extract_mov_audio.py` | Pulls only the PCM audio track out of a huge remote .mov (reads the index, fetches just the audio chunks) so cameras can be synced before downloading video. |

Grade used for A023:

```
python make_bmd_lut.py -o grade_a023.cube --exposure 0.5 --contrast 1.4 \
    --saturation 1.1 --tint -0.05 --warmth -0.02 --black -0.007
```

Grade used for C0386 (Sony, already Rec.709, just dim):

```
curves=all='0/0 0.06/0.05 0.25/0.33 0.5/0.6 0.8/0.86 1/1',colorbalance=rm=-0.03:bm=0.02,eq=saturation=1.04
```

Python deps: `numpy scipy opencv-python-headless colour-science mediapipe`
(MediaPipe also needs `libegl1 libgles2` on Linux). Models: MediaPipe
`efficientdet_lite2.tflite`, `pose_landmarker_full.task`, `face_landmarker.task`.
