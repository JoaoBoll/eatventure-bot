"""EatVenture AI — ponto de entrada (python src/main.py)."""

import argparse
from functools import partial
import os
from pathlib import Path
import subprocess
import sys
import time

from core import config, log
from core.cli import ArgumentParser, configure_locale
from core.i18n import t
from core.config import (
    AI_WINDOW_NAME,
    AI_WINDOW_POSITION,
    DEVICE_SERIAL,
    LOG_DIR,
    LOG_LEVEL,
    DATASET_SAVE,
    SCRCPY_EXTRA_ARGS,
    SCRCPY_PATH,
    SHOW_AI_VISION,
    SHOW_SCRCPY,
    STATUS_PANEL,
    STATUS_PANEL_INTERVAL,
    VISION_FILTER_BY_STATE,
    WINDOW_HEIGHT,
    WINDOW_WIDTH,
)


def parse_args(argv=None):
    configure_locale(argv)

    parser = ArgumentParser(
        description=t("terminal.main_description"),
    )
    parser.add_argument("--state-dir", type=Path, help=t("terminal.state_dir_help"))
    parser.add_argument("--detector", choices=("templates", "continuous", "ai"), default=config.DETECTOR_MODE)

    parser.add_argument(
        "--device",
        metavar="SERIAL",
        help=(
            t("terminal.main_device_help")
        ),
    )

    parser.add_argument(
        "--ai-collect",
        action="store_true",
        help=t("terminal.ai_collect_help"),
    )

    parser.add_argument(
        "--log",
        action="store_true",
        help=t("terminal.log_help"),
    )

    parser.add_argument(
        "--layout-only",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    return parser.parse_args(argv)


# Registra também erros ao importar as dependências durante a execução direta.
if __name__ == "__main__":
    log.setup(LOG_LEVEL, log_dir=LOG_DIR if parse_args().log else None)

import cv2

from actions.manager import ActionManager
from capture.screen import ScreenCapture
from core import devices
from core.app_guard import EatventureGuard
from core.battery import BatteryMonitor
from core.block_regions import load_block_regions
from core.device_session import device_session
from core.state_machine import StateMachine
from core.status import StatusPanel, formata_bateria
from dataset.recorder import DatasetRecorder
from vision.detector import Detector
from vision.template_updater import DefaultTemplateScanner
from vision.worker import EngineWorker, VisionWorker

logger = log.get("main")


def terminate_previous_scrcpy(device_id):
    if os.name == "nt":
        command = (
            "$serial = $env:EATVENTURE_CLEANUP_SERIAL; "
            "Get-CimInstance Win32_Process -Filter \"Name = 'scrcpy.exe'\" "
            "-ErrorAction SilentlyContinue | "
            "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($serial, [StringComparison]::OrdinalIgnoreCase) } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        environment = os.environ.copy()
        environment["EATVENTURE_CLEANUP_SERIAL"] = device_id
        try:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
                env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning(t("messages.capture_previous_cleanup_failed", error=str(error)))
        return

    try:
        output = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning(t("messages.capture_previous_cleanup_failed", error=str(error)))
        return

    executable = os.path.basename(SCRCPY_PATH)
    for line in output.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue
        pid_text, command_line = fields
        if not pid_text.isdigit():
            continue
        if os.path.basename(command_line.split()[0]) != executable:
            continue
        if device_id not in command_line:
            continue
        try:
            os.kill(int(pid_text), 9)
        except (ProcessLookupError, PermissionError, OSError):
            continue


def start_scrcpy(device_id):

    window_title = "EatVenture"

    logger.info(t("terminal.starting", title=window_title))

    process = subprocess.Popen(
        [
            SCRCPY_PATH,

            "--serial",
            device_id,

            "--window-title",
            window_title,
        ]
        + list(SCRCPY_EXTRA_ARGS),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    process.output_thread = log.start_process_output(process, "scrcpy", (device_id,))
    return process


def setup_window():

    cv2.namedWindow(AI_WINDOW_NAME, cv2.WINDOW_NORMAL)

    cv2.resizeWindow(
        AI_WINDOW_NAME,
        WINDOW_WIDTH,
        WINDOW_HEIGHT,
    )

    cv2.moveWindow(AI_WINDOW_NAME, *AI_WINDOW_POSITION)


def build_recorder(ai_collect=None):
    """Gravador local do dataset, ou None se desligado."""

    dataset_enabled = ai_collect if ai_collect is not None else DATASET_SAVE

    if not dataset_enabled:
        return None

    return DatasetRecorder(
        session=os.environ.get("EATVENTURE_SESSION_ID") or None,
    )


def read_detections(vision):
    """(detecções, idade, frame, instante_do_frame). O frame é o que GEROU as detecções, não o mais recente — mantém imagem e rótulo consistentes no dataset."""

    frame, detections, frame_time = vision.get_input()

    lag = (
        max(0.0, time.monotonic() - frame_time)
        if frame_time
        else 0.0
    )

    return detections, lag, frame, frame_time


def render_ai_frame(frame, detector, detections, stats):
    height, width = frame.shape[:2]
    scale = min(WINDOW_WIDTH / width, WINDOW_HEIGHT / height, 1.0)
    if scale < 1.0:
        output = cv2.resize(
            frame, (int(round(width * scale)), int(round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        output = frame.copy()
    stats = {
        **stats, "coverage": detector.template_coverage(),
        "detector_mode": getattr(detector, "mode", "templates"),
        "model": getattr(detector, "model_label", None),
    }
    return detector.draw(output, detections, stats, scale=scale)


def render_template_discovery_frame(frame, detector, detections, categories):
    """Renderiza a última passada do atualizador, separada da visão do bot."""

    category_label = ", ".join(categories or ()) or t("messages.all_categories")
    return render_ai_frame(
        frame,
        detector,
        detections,
        {
            "detector_mode": "template_discovery",
            "state": t("messages.template_discovery_state", categories=category_label),
            "searched": getattr(detector, "last_searched", None),
            "searchable": getattr(detector, "last_total", None),
            "detections": len(detections),
        },
    )


def run_loop(
    capture,
    vision,
    detector,
    state_machine,
    actions,
    battery,
    panel=None,
    auto_trainer=None,
    runtime=None,
    app_guard=None,
    recorder=None,
    engine_worker=None,
    session_should_stop=None,
):

    last_version = 0
    pause_started = None
    pause_label = None
    resume_floor = 0.0
    current_resolution = None
    current_frame_size = None
    web_preview_time = window_preview_time = 0.0
    metrics_at = 0.0
    vision_metrics = {}

    def update_panel():
        nonlocal metrics_at, vision_metrics
        if panel is not None or runtime is not None:
            now = time.monotonic()
            if now - metrics_at >= 0.5:
                metrics_at = now
                def percentiles(meter):
                    if meter is None or not hasattr(meter, "percentiles"):
                        return [None, None]
                    return [None if value is None else round(value * 1000, 1)
                            for value in meter.percentiles()]

                vision_metrics = {
                    "capture_decode_ms_p50_p95": percentiles(getattr(capture, "decode_duration", None)),
                    "detection_ms_p50_p95": percentiles(getattr(vision, "duration", None)),
                    "frame_to_detection_ms_p50_p95": percentiles(getattr(vision, "latency", None)),
                    "frame_to_action_ms_p50_p95": percentiles(getattr(state_machine, "action_latency", None)),
                    "discovery_ms_p50_p95": percentiles(getattr(detector, "discovery_duration", None)),
                    "discovery_progress": getattr(detector, "discovery_progress", (0, 0)),
                    "template_coverage": (
                        detector.template_coverage() if hasattr(detector, "template_coverage") else None
                    ),
                    "searched": getattr(detector, "last_searched", 0),
                    "searchable": getattr(detector, "last_total", 0),
                }
            resumo = state_machine.summary()
            resumo.update(vision_metrics)
            resumo["templates"] = detector.template_count(*(current_frame_size or ()))
            resumo["dados_sessao"] = recorder.stats()["saved"] if recorder is not None else 0
            resumo["vision_error"] = vision.last_error
            resumo["detector_mode"] = getattr(detector, "mode", "templates")
            resumo["model"] = getattr(detector, "model_label", None)
            resumo["template_discovery"] = bool(
                getattr(detector, "learn_resolution_templates", False)
            )
            resumo["vision_failures"] = vision.consecutive_failures
            resumo["vision_last_success_age"] = (
                max(0.0, time.monotonic() - vision.last_success_at)
                if vision.last_success_at else None
            )
            if current_resolution is not None:
                resumo["resolution"] = current_resolution
            if isinstance(actions.physical_size, tuple):
                resumo["physical_resolution"] = "x".join(map(str, actions.physical_size))
            if pause_started is not None:
                resumo["estado"] = pause_label or "PAUSADO"
            if runtime is not None:
                runtime.publish(
                    resumo, fps=vision.get_fps(), capture_fps=capture.get_fps(),
                    templates=resumo["templates"], battery=battery.get(),
                )
            if panel is None:
                return
            panel.update(
                resumo,
                extra=(
                    f"{vision.get_fps():.1f} fps"
                    f" | {vision.get_duration() * 1000:.0f} ms"
                    f" | {formata_bateria(battery.get())}"
                ),
                misses=detector.miss_report(),
            )

    while True:

        if session_should_stop is not None and session_should_stop():
            break
        if runtime is not None:
            if runtime.should_stop():
                break
            runtime.preview.requested()

        training_paused = auto_trainer is not None and auto_trainer.pause_requested
        template_paused = runtime is not None and runtime.should_pause()
        paused = training_paused or template_paused
        pause_label = (
            "PAUSADO PARA TEMPLATE" if template_paused
            else "PAUSADO PARA TREINO" if training_paused
            else None
        )
        # Timeout curto para a janela do OpenCV continuar respondendo
        # (e o ESC funcionar) mesmo se o stream travar.
        frame, version, timestamp = capture.get_frame(
            since_version=last_version,
            timeout=0.2,
        )

        if not capture.is_running():
            raise RuntimeError(t("messages.capture_stream_ended"))

        if vision.consecutive_failures >= config.VISION_FAILURE_LIMIT:
            update_panel()
            raise RuntimeError(
                t("messages.detector_failure_limit", value_1=vision.consecutive_failures, value_2=vision.last_error)
            )
        if not vision.is_alive():
            raise RuntimeError(t("messages.vision_thread_ended", value_1=vision.last_error or t("messages.unknown_reason")))

        if paused:
            if pause_started is None:
                pause_started = time.monotonic()
                vision.set_frame_floor(float("inf"))
                logger.info(
                    t("messages.bot_paused"),
                    t("messages.template_selection_pause") if template_paused else t("messages.automatic_training_pause"),
                )
            recorder = state_machine.recorder
            food_release_requested = state_machine.interrupt_food_press()
            if (
                training_paused and food_release_requested and not actions.is_busy()
                and (recorder is None or recorder.prepare_for_training())
            ):
                auto_trainer.acknowledge_pause()
        elif pause_started is not None:
            resume_floor = time.monotonic()
            state_machine.resume_after_pause(resume_floor - pause_started)
            pause_started = None
            logger.info(t("messages.training_finished"))

        if frame is None or version == last_version:
            if not paused:
                state_machine.check_food_timeout()
            update_panel()
            if SHOW_AI_VISION and cv2.waitKey(1) & 0xFF == 27:
                break
            continue

        last_version = version

        altura_frame, largura_frame = frame.shape[:2]
        frame_size = (largura_frame, altura_frame)
        if frame_size != current_frame_size:
            current_frame_size = frame_size
            current_resolution = f"{largura_frame}x{altura_frame}"
            logger.info(
                t("messages.scan_frame_resolution"),
                current_resolution, detector.template_count(*frame_size),
            )

        actions.set_frame_size(largura_frame, altura_frame)

        detections, lag, detect_frame, detect_time = [], 0.0, None, 0.0
        guard_blocking = False
        if not paused:
            floor = state_machine.frame_floor()
            if resume_floor:
                floor = max(floor, resume_floor)
            vision.set_frame_floor(floor)
            wanted_categories = state_machine.wanted_categories()
            if VISION_FILTER_BY_STATE:
                vision.set_categories(wanted_categories)
            vision.set_frame(frame, timestamp, discovery_categories=wanted_categories)
            if engine_worker is not None:
                engine_worker.set_frame(frame)

            detections, lag, detect_frame, detect_time = (
                read_detections(vision)
            )
            if app_guard is not None and engine_worker is not None and state_machine.state == StateMachine.NORMAL:
                # A checagem pode ter sido solicitada no frame anterior e
                # uma ação concluída depois disso. Nesse caso ela não prova
                # mais inatividade e jamais pode reiniciar o jogo.
                app_guard.cancel_scan_if_activity(
                    state_machine.last_meaningful_action_time,
                )
                pending_scan = app_guard.pending_scan()
                if pending_scan is not None:
                    result = engine_worker.result(pending_scan)
                    if result is not None:
                        if app_guard.resolve_scan(result):
                            state_machine.confirm_game_visible()
                        guard_blocking = app_guard.startup_validation
                    else:
                        guard_blocking = app_guard.startup_validation
                elif app_guard.needs_startup_scan():
                    app_guard.request_scan(engine_worker.request_scan())
                    guard_blocking = True
                # Qualquer ação do bot, inclusive swipe, reinicia o prazo.
                elif app_guard.needs_scan(state_machine.last_meaningful_action_time):
                    if recorder is not None:
                        recorder.discard_since(state_machine.last_meaningful_action_wall)
                    app_guard.request_scan(engine_worker.request_scan())
            elif app_guard is not None:
                app_guard.cancel_scan()

            if detect_frame is not None and (
                detect_frame.shape[:2] != frame.shape[:2]
                or detect_time <= resume_floor
            ):
                detections, detect_frame, detect_time = [], None, 0.0

        if not paused and not guard_blocking and detect_frame is not None and detect_time > 0:
            state_machine.update(
                detections,
                lag,
                detect_frame,
                detect_time,
            )
        elif not paused:
            state_machine.check_food_timeout()

        update_panel()

        web_vision = runtime is not None and runtime.preview.requested()
        if not SHOW_AI_VISION and not web_vision:
            continue

        stats = {
            "capture_fps": capture.get_fps(),
            "detect_fps": vision.get_fps(),
            "detect_ms": vision.get_duration() * 1000,
            "lag": lag,

            # Leitura em memória: dumpsys custa ~56 ms e não pode entrar aqui.
            "battery": battery.get(),
            "cycle": state_machine.cycle_stats(),
            "state": (
                "PAUSADO PARA TEMPLATE" if template_paused
                else "PAUSADO PARA TREINO" if paused
                else state_machine.state
            ),
            "searched": detector.last_searched,
            "searchable": detector.last_total,
            "detections": len(detections),
            "waiting_settle": vision.waiting_settle,
            "vision_error": (
                vision.last_error if vision.is_alive()
                else vision.last_error or t("messages.vision_thread_stopped")
            ),
        }

        # Uma análise sem detecções ainda tem um frame próprio.
        vision_frame, vision_time = (
            (detect_frame, detect_time) if detect_frame is not None else (frame, timestamp)
        )
        if web_vision:
            preview_mode = runtime.preview.mode()
            preview_frame, preview_time, render = frame, timestamp, None
            if preview_mode == "template_discovery":
                discovery = detector.template_discovery_preview()
                discovery_detections, categories = (), None
                if discovery is not None and not paused:
                    analyzed_frame, analyzed_detections, analyzed_categories, analyzed_time = discovery
                    if analyzed_frame.shape[:2] == frame.shape[:2] and analyzed_time > resume_floor:
                        preview_frame, preview_time = analyzed_frame, analyzed_time
                        discovery_detections, categories = analyzed_detections, analyzed_categories
                render = partial(
                    render_template_discovery_frame,
                    detector=detector,
                    detections=discovery_detections,
                    categories=categories,
                )
            elif preview_mode == "vision":
                preview_frame, preview_time = vision_frame, vision_time
                render = partial(
                    render_ai_frame, detector=detector, detections=detections, stats=stats,
                )

            # O frame ao vivo pode ter sido enviado antes de terminar uma análise.
            if preview_time >= web_preview_time and runtime.preview.submit(preview_frame, render):
                web_preview_time = preview_time

        if SHOW_AI_VISION:
            if vision_time >= window_preview_time:
                ai_frame = render_ai_frame(vision_frame, detector, detections, stats)
                cv2.imshow(AI_WINDOW_NAME, ai_frame)
                window_preview_time = vision_time
            # ESC só chega aqui, é esta janela que recebe teclas.
            if cv2.waitKey(1) & 0xFF == 27:
                break


def main(argv=None, runtime=None):

    args = parse_args(argv)

    log.setup(LOG_LEVEL, log_dir=LOG_DIR if args.log else None)

    # --device manda no config, o config manda na pergunta.
    # Ctrl+C aqui é desistência do usuário, não erro.
    try:

        device_id = devices.resolver(args.device or DEVICE_SERIAL)

    except KeyboardInterrupt:

        logger.info(t("messages.cancelled"))

        return 1

    hardware = devices.hardware_serial(device_id)
    with device_session(
        config.PROJECT_ROOT / "local" / "device-sessions", hardware or config.DEVICE_PROFILE_ID or device_id,
        cancelled=runtime.should_stop if runtime is not None else None,
    ) as session_should_stop:
        if session_should_stop is not None:
            return _run_device(args, runtime, device_id, hardware, session_should_stop)


def _run_device(args, runtime, device_id, hardware, session_should_stop):
    windows = [
        name
        for name, enabled in (
            ("IA", SHOW_AI_VISION),
            ("scrcpy", SHOW_SCRCPY),
        )
        if enabled
    ]

    logger.info(
        t("messages.window_exit_info"),
        ", ".join(windows) or t("messages.headless_windows"),
        t("messages.exit_keys") if SHOW_AI_VISION else t("messages.exit_ctrl_c"),
    )

    scrcpy_process = None

    capture = ScreenCapture(device_id)

    # O modo contínuo é autônomo: basta iniciar o bot. Ele coleta rótulos
    # confirmados pelos templates e agenda o treino local quando houver lote.
    recorder = build_recorder(
        ai_collect=True if args.ai_collect or args.detector == "continuous" else None
    )

    # O aprendizado por resolução independe da coleta do dataset.
    terminal_blocks = (
        []
        if config.DEVICE_PROFILE_ID
        else load_block_regions(device_id, args.state_dir)
    )
    if args.detector == "ai":
        from vision.model_detector import ModelDetector
        detector = ModelDetector(block_regions=[*config.BLOCK_REGIONS, *terminal_blocks])
    elif args.detector == "continuous":
        from vision.model_detector import ContinuousDetector
        detector = ContinuousDetector(block_regions=[*config.BLOCK_REGIONS, *terminal_blocks])
    else:
        detector = Detector(
            block_regions=[*config.BLOCK_REGIONS, *terminal_blocks],
            layout_only=args.layout_only,
            learn_resolution_templates=False if args.layout_only else None,
        )
    logger.info(t("messages.detection_mode"), args.detector)

    vision = VisionWorker(detector)

    actions = ActionManager(device_id)
    app_guard = EatventureGuard(actions.android)
    engine_detector = None
    engine_worker = None
    if app_guard.enabled:
        app_guard.lock_portrait()
        # O guardião precisa funcionar antes de existir qualquer override da
        # resolução. O scanner usa diretamente os defaults já carregados.
        engine_detector = DefaultTemplateScanner(detector)
        engine_worker = EngineWorker(engine_detector)

    state_machine = StateMachine(actions, recorder, detector)

    battery = BatteryMonitor(actions.android)

    # device_id já vem resolvido do adb: é o serial real em uso mesmo
    # quando veio da pergunta interativa, não do config.
    panel = (
        StatusPanel(
            device_id,
            interval=STATUS_PANEL_INTERVAL,
            stream=log.console_stream(),
            templates=detector.template_count(),
        )
        if STATUS_PANEL
        else None
    )

    if panel is not None:
        log.set_console_panel(panel)

    try:

        if session_should_stop() or (runtime is not None and runtime.should_stop()):
            return
        terminate_previous_scrcpy(device_id)
        capture.cleanup_previous_sessions(hardware=hardware)
        if session_should_stop() or (runtime is not None and runtime.should_stop()):
            return

        if SHOW_SCRCPY:
            scrcpy_process = start_scrcpy(device_id)

        capture.start()

        vision.start()

        if engine_worker is not None:
            engine_worker.start()

        actions.start()

        battery.start()

        if recorder:

            recorder.start()

        if SHOW_AI_VISION:

            setup_window()

        run_loop(
            capture,
            vision,
            detector,
            state_machine,
            actions,
            battery,
            panel,
            auto_trainer=recorder.auto_trainer if recorder else None,
            runtime=runtime,
            app_guard=app_guard,
            recorder=recorder,
            engine_worker=engine_worker,
            session_should_stop=session_should_stop,
        )

    except KeyboardInterrupt:

        logger.info(t("messages.user_interrupted"))

    finally:

        if runtime is not None:
            runtime.preview.stop()

        if panel is not None:
            try:
                panel.close()
            finally:
                log.set_console_panel(None)

        logger.info(t("messages.bot_stopping"))

        # Solta um toque ativo antes de aguardar as outras filas.
        actions.stop()

        # Fecha a amostra pendente e termina a fila local.
        if recorder:

            recorder.stop()

        battery.stop()

        vision.stop()

        if engine_worker is not None:
            engine_worker.stop()

        detector.stop()

        if engine_detector is not None:
            engine_detector.stop()

        capture.stop()

        if SHOW_AI_VISION:
            cv2.destroyAllWindows()

        if scrcpy_process:

            scrcpy_process.terminate()

            try:

                scrcpy_process.wait(timeout=2)

            except subprocess.TimeoutExpired:

                scrcpy_process.kill()
                scrcpy_process.wait(timeout=2)

            output_thread = getattr(scrcpy_process, "output_thread", None)
            if output_thread is not None:
                output_thread.join(timeout=2)


if __name__ == "__main__":
    from core.recovery import run_with_retries

    sys.exit(run_with_retries(main))
