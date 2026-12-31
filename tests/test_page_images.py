import io
import random
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

from library.page_images import SAME_ALBUM_THRESHOLD, match_share, read_page_images


def write_cbz(path: Path, pages: Sequence[int], *, scale: int = 16, quality: int = 95,
              first_number: int = 1) -> None:
    with ZipFile(path, 'w') as archive:
        for number, seed in reversed(list(enumerate(pages, first_number))):
            rng = random.Random(seed)
            pixels = bytes(rng.randrange(256) for _ in range(72))
            with Image.frombytes('L', (9, 8), pixels) as base:
                with base.resize((9 * scale, 8 * scale), Image.Resampling.NEAREST) as image:
                    with io.BytesIO() as data:
                        image.save(data, 'JPEG', quality=quality)
                        archive.writestr(f'{number}.jpg', data.getvalue())


class PageImageTests(unittest.TestCase):
    def test_resized_recompressed_pages_match(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / 'first.cbz', Path(folder) / 'second.cbz'
            write_cbz(first, range(6))
            write_cbz(second, range(6), scale=32, quality=55, first_number=7)
            self.assertGreaterEqual(match_share(read_page_images(first), read_page_images(second)),
                                    SAME_ALBUM_THRESHOLD)

    def test_different_books_do_not_match(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / 'first.cbz', Path(folder) / 'second.cbz'
            write_cbz(first, range(6))
            write_cbz(second, range(6, 12))
            self.assertLess(match_share(read_page_images(first), read_page_images(second)),
                            SAME_ALBUM_THRESHOLD)

    def test_volume_is_only_part_of_an_integral(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            volume, integral = Path(folder) / 'volume.cbz', Path(folder) / 'integral.cbz'
            write_cbz(volume, range(4, 8))
            write_cbz(integral, range(12))
            self.assertAlmostEqual(match_share(read_page_images(volume), read_page_images(integral)),
                                   4 / 12)
