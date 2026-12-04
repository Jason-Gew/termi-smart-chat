"""The info toggle tooltip must remain readable at the screen's right edge."""
from textual.widgets import Tooltip

from termi_smart_chat import i18n
from tests.tui.test_upgrade import setup


async def test_info_toggle_tooltip_is_fully_visible(tmp_path):
    app, _ = setup(tmp_path)
    app.TOOLTIP_DELAY = 0.05
    previous = i18n.current()
    try:
        async with app.run_test(size=(80, 24), tooltips=True) as pilot:
            await pilot.pause()
            main = app.main_screen
            for size, language in [((80, 24), "zh_CN"), ((160, 50), "en_US")]:
                await pilot.resize_terminal(*size)
                i18n.load(language)
                main._sync_info_toggle()
                for hidden in (False, True):
                    main.set_class(hidden, "-info-hidden")
                    main._sync_info_toggle()
                    await pilot.hover("#chat-view", offset=(1, 1))
                    await pilot.pause()
                    await pilot.hover("#info-toggle", offset=(1, 1))
                    await pilot.pause(0.15)
                    tooltip = main.query_one(Tooltip)
                    expected = i18n.t("info.expand" if hidden else "info.collapse")
                    lines = [strip.text for strip in main._compositor.render_strips()]
                    assert tooltip.display
                    assert expected in "\n".join(lines)
                    assert tooltip.region.x >= 0
                    assert tooltip.region.right <= size[0]
    finally:
        i18n.load(previous)
