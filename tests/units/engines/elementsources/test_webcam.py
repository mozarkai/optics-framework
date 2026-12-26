from unittest.mock import Mock

import pytest

from optics_framework.engines.elementsources import webcam


@pytest.mark.parametrize("error", [ConnectionRefusedError, KeyboardInterrupt])
def test_reader_closes_socket_when_connect_fails(monkeypatch, tmp_path, error):
    (tmp_path / webcam.SOCKET_NAME).touch()
    monkeypatch.setattr(webcam.socket, "AF_UNIX", 1, raising=False)
    sock = Mock()
    failure = error("connection interrupted")
    sock.connect.side_effect = failure
    monkeypatch.setattr(webcam.socket, "socket", Mock(return_value=sock))
    monkeypatch.setattr(webcam.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(webcam.WebcamReader, "_launch", Mock())
    unload = Mock()
    monkeypatch.setattr(webcam, "_unload", unload)

    with pytest.raises(error) as raised:
        webcam.WebcamReader(0, None, None)

    assert raised.value is failure
    sock.close.assert_called_once_with()
    unload.assert_called_once()


def test_reader_keeps_connected_socket_until_release(monkeypatch, tmp_path):
    socket_path = tmp_path / webcam.SOCKET_NAME
    socket_path.touch()
    monkeypatch.setattr(webcam.socket, "AF_UNIX", 1, raising=False)
    sock = Mock()
    monkeypatch.setattr(webcam.socket, "socket", Mock(return_value=sock))
    monkeypatch.setattr(webcam.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(webcam.WebcamReader, "_launch", Mock())
    monkeypatch.setattr(webcam, "_unload", Mock())

    reader = webcam.WebcamReader(0, None, None)
    sock.connect.assert_called_once_with(str(socket_path))
    sock.close.assert_not_called()

    reader.release()
    sock.close.assert_called_once_with()
