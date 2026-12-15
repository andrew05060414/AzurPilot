import imageio.v2 as imageio
import numpy as np

from module.base.button import Button


def test_single_frame_gif_match_exact_area_returns_true(tmp_path):
    area = (100, 100, 120, 115)
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    y, x = np.indices((area[3] - area[1], area[2] - area[0]))
    template = np.stack([
        (x * 17 + y * 3) % 256,
        (x * 5 + y * 11) % 256,
        (x * 13 + y * 7) % 256,
    ], axis=2).astype(np.uint8)
    frame[area[1]:area[3], area[0]:area[2]] = template

    path = tmp_path / 'one-frame.gif'
    imageio.mimsave(path, [frame], format='GIF', loop=0)
    loaded = imageio.mimread(path)[0][:, :, :3].copy()

    button = Button(area=area, color=(0, 0, 0), button=area, file=str(path))

    assert button.match(loaded, offset=(5, 5), similarity=0.85)
