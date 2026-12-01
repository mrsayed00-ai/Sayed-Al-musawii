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
| 6b | `floor_masks.py` | From the stage camera's plan: when there is speech but nobody on stage has the mic up, the voice is from the floor. Writes the audience camera's speech mask (and a stage-talk mask for its per-seat baseline). |
| 7 | `make_edl.py` | Two-camera edit decisions: audience camera when someone in the audience speaks into a mic (and its virtual camera follows them), short audience cutaways at pauses, minimum shot length. |
| 8 | `render_multicam.py` | Renders the EDL: each shot from its own camera, grade and path, with the stage audio continuous underneath. |
| - | `voice_masks.py` | Low/high voice-pitch masks; used to split back-to-back questions from different people (`plan_camera.py --voice-split`). |
| - | `extract_mov_audio.py` | Pulls only the PCM audio track out of a huge remote .mov (reads the index, fetches just the audio chunks) so cameras can be synced before downloading video. |

Grade used for A023:

```
python make_bmd_lut.py -o grade_a023.cube --exposure 0.5 --contrast 1.4 \
    --saturation 1.1 --tint -0.05 --warmth -0.02 --black -0.007
```

Grade used for C0386 (Sony, already Rec.709 but underexposed):

```
curves=all='0/0 0.04/0.045 0.15/0.26 0.35/0.52 0.6/0.76 0.85/0.93 1/1',colorbalance=rm=-0.02:bm=0.02:rh=0.01,eq=saturation=1.06
```

Audience camera (wide shot of a seated audience):

```
# detect on 3x2 tiles through a brightening LUT, or seated people in the back rows are missed
python make_gamma_lut.py -o bright.cube --gamma 1.8
python analyze_speakers.py c0386.mp4 --models models -o spk_sony.npz --fps 2 --det-every 1 \
    --det-width 960 --tiles 3x2 --min-person-h 0.06 --max-persons 24 --no-face --lut bright.cube
python plan_camera.py spk_stage.npz --audio stage.wav --mic-only -o cam_stage.npz   # stage first
python floor_masks.py cam_stage.npz --offset 10.073 -o floor
python plan_camera.py spk_sony.npz --audio c0386.mp4 -o cam_sony.npz --per-run --prior-mode tiebreak \
    --speech-mask floor_floor.npz --spatial-baseline --baseline-mask floor_stage.npz \
    --voice-split c0386_voice --idle full
```

Python deps: `numpy scipy opencv-python-headless colour-science mediapipe`
(MediaPipe also needs `libegl1 libgles2` on Linux). Models: MediaPipe
`efficientdet_lite2.tflite`, `pose_landmarker_full.task`, `face_landmarker.task`.
