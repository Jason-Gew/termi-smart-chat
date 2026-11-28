"""The info toggle tooltip must remain readable at the screen's right edge."""
import pytest
from textual.widgets import Tooltip

from termi_smart_chat import i18n
from tests.tui.test_upgrade import setup


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
@pytest.mark.parametrize("size", [(80, 24), (120, 40), (160, 50)])
@pytest.mark.parametrize("offset", [(0, 0), (1, 1), (2, 2)])
async def test_info_toggle_tooltip_is_fully_visible(tmp_path, language, size, offset):
    app, _ = setup(tmp_path)
    app.TOOLTIP_DELAY = 0.05
    async with app.run_test(size=size, tooltips=True) as pilot:
        await pilot.pause()
        i18n.load(language)
        main = app.main_screen
        main._sync_info_toggle()
        for hidden in (False, True):
            if hidden:
                await pilot.hover("#chat-view", offset=(1, 1))
                main.action_toggle_info()
                await pilot.pause()
            await pilot.hover("#info-toggle", offset=offset)
            await pilot.pause(0.2)
            tooltip = main.query_one(Tooltip)
            expected = i18n.t("info.expand" if hidden else "info.collapse")
            lines = [strip.text for strip in main._compositor.render_strips()]
            assert tooltip.display
            assert expected in "\n".join(lines)
            assert tooltip.region.x >= 0
            assert tooltip.region.right <= size[0]
