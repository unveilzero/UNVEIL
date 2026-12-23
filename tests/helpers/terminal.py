"""Run a program in a pseudo terminal and answer its questions."""
import os
import select
import subprocess


def run_in_terminal(command, answers, **options):
    """Answer each prompt when it appears. The output is all that the terminal shows, typed keys included."""
    import pty

    screen, terminal = pty.openpty()
    with subprocess.Popen(
        command, stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True, **options,
    ) as process:
        os.close(terminal)
        output = b""
        try:
            for prompt, answer in answers:
                seen = len(output)
                while prompt.encode() not in output[seen:]:
                    shown = _read(screen)
                    assert shown, f"No prompt {prompt!r} in: {output.decode()}"
                    output += shown
                os.write(screen, answer.encode())
            while shown := _read(screen):
                output += shown
        except BaseException:
            process.kill()
            raise
        finally:
            os.close(screen)
    return subprocess.CompletedProcess(command, process.returncode, output.decode().replace("\r\n", "\n"))


def _read(screen):
    """The next byte from the terminal, or nothing after the last program stops."""
    assert select.select([screen], [], [], 120)[0], "The program waits and shows nothing."
    try:
        return os.read(screen, 1)
    except OSError:  # Linux reports the end this way.
        return b""
