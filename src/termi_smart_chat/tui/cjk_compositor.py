"""避免 Textual 合成器在被遮挡的底层控件边界处切分双宽 CJK 字符。"""

from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from typing import cast

from textual._compositor import ChopsUpdate, Compositor
from textual.geometry import Region
from textual.strip import Strip


class CjkSafeCompositor(Compositor):
    """合并同一控件的连续未遮挡区间，防止底层控件边界将悬浮层（如 Toast）的中文字符拦腰切碎。"""

    def _render_chops_with_ends(
        self,
        crop: Region,
        is_rendered_line: Callable[[int], bool],
    ) -> tuple[list[dict[int, Strip]], list[list[int]]]:
        cuts = self.cuts
        height = len(cuts)
        covered = [[False] * max(0, len(cut_set) - 1) for cut_set in cuts]
        runs: list[list[tuple[int, int, Strip]]] = [[] for _ in range(height)]

        renders = self._get_renders(crop)
        intersection = Region.intersection

        for region, clip, strips in renders:
            render_region = intersection(region, clip)
            render_x = render_region.x
            first_cut, last_cut = render_region.column_span

            for y, strip in zip(render_region.line_range, strips):
                if not is_rendered_line(y):
                    continue

                line_cuts = cuts[y]
                line_covered = covered[y]
                start_idx = bisect_left(line_cuts, first_cut)
                end_idx = bisect_left(line_cuts, last_cut)
                idx = start_idx

                while idx < end_idx:
                    if line_covered[idx]:
                        idx += 1
                        continue
                    run_start = idx
                    while idx < end_idx and not line_covered[idx]:
                        line_covered[idx] = True
                        idx += 1
                    run_x1 = line_cuts[run_start]
                    run_x2 = line_cuts[idx]
                    if run_x1 == first_cut and run_x2 == last_cut:
                        run_strip = strip
                    else:
                        run_strip = strip.crop(run_x1 - render_x, run_x2 - render_x)
                    runs[y].append((run_x1, run_x2, run_strip))

        chops: list[dict[int, Strip]] = []
        chop_ends: list[list[int]] = []
        for line_runs in runs:
            line_runs.sort(key=lambda item: item[0])
            chops.append({x1: s for x1, _x2, s in line_runs})
            chop_ends.append([x2 for _x1, x2, _s in line_runs])
        return chops, chop_ends

    def _render_chops(
        self,
        crop: Region,
        is_rendered_line: Callable[[int], bool],
    ) -> Sequence[Mapping[int, Strip]]:
        chops, _ = self._render_chops_with_ends(crop, is_rendered_line)
        return cast("Sequence[Mapping[int, Strip]]", chops)

    def render_partial_update(self) -> ChopsUpdate | None:
        screen_region = self.size.region
        update_regions = self._dirty_regions.copy()
        self._dirty_regions.clear()
        if not update_regions:
            return None
        crop = Region.from_union(update_regions).intersection(screen_region)
        spans = list(self._regions_to_spans(update_regions))
        is_rendered_line = {y for y, _, _ in spans}.__contains__
        chops, chop_ends = self._render_chops_with_ends(crop, is_rendered_line)

        expanded_spans: list[tuple[int, int, int]] = []
        for y, x1, x2 in spans:
            new_x1, new_x2 = x1, x2
            for rx1, rx2 in zip(chops[y].keys(), chop_ends[y]):
                if rx2 <= x1 or rx1 >= x2:
                    continue
                if rx1 < new_x1:
                    new_x1 = rx1
                if rx2 > new_x2:
                    new_x2 = rx2
            expanded_spans.append((y, new_x1, new_x2))

        return ChopsUpdate(chops, expanded_spans, chop_ends)
