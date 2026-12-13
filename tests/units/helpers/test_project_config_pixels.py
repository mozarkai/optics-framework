from optics_framework.helper import project_config


def test_bluetooth_wizard_prompts_again_after_an_invalid_screen_width(monkeypatch):
    answers = iter(['ios', '', '²', '0', '١٠٨٠', '1920', 'none', 'INFO'])
    monkeypatch.setattr(project_config, '_ask', lambda *args, **kwargs: next(answers))
    monkeypatch.setattr(project_config, '_confirm', lambda *args, **kwargs: False)
    monkeypatch.setattr(project_config, '_detected_dongle', lambda: '')

    config = project_config.prompt_project_config(platform='bluetooth')
    assert (config['width'], config['height']) == (1080, 1920)
