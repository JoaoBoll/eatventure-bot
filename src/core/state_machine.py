"""Máquina de estados: tabela de regras por estado, única função _act, timeout por estado."""

import logging
from core.i18n import t
import time
from collections import Counter

from core import log
from core.metrics import DurationMeter, formata_duracao
from core.config import (
    ACTION_COOLDOWN,
    ACTION_SETTLE,
    CYCLE_CATEGORIES,
    DELIVERY_ENABLED,
    DISMISS_ACTIONS,
    DISMISS_ATTEMPTS_BEFORE_SCROLL,
    EXPLORATION_DELAY,
    EXPLORATION_DELAY_AFTER_ACTION,
    FOOD_IGNORE_IOU,
    FOOD_INDICATOR_POSITION_TOLERANCE,
    FOOD_MAX_ATTEMPTS,
    MAX_DETECTION_AGE,
    MAX_SWIPES,
    PHASE_HISTORY_LIMIT,
    REPEATED_ACTION_WARNING,
    STATE_ENTRY_SETTLE,
    STATE_TIMEOUTS,
    SWIPE_START_DIRECTION,
    SWIPE_WAIT_FOR_NO_ACTION,
    SWIPE_WAITING_TIME,
    UPGRADE_FOOD_MAX_HOLD,
    UP_FOOD_WAIT,
    VIEW_MOVING_ACTIONS,
)

logger = log.get("state")


NORMAL = "NORMAL"
RENOVATE = "RENOVATE"
FOOD = "FOOD"
NEW_POINT = "NEW_POINT"
UPGRADE = "UPGRADE"
DELIVERY = "DELIVERY"
HELPER = "HELPER"


# Regras: (categoria, ação, próximo estado). Ordem = prioridade
# (a primeira categoria encontrada é a única executada no
# frame); next_state None mantém o estado atual.

# Sinais que ainda permitem agir no painel de comida após o timeout.
FOOD_PANEL_CATEGORIES = frozenset({"gray_max", "gray_coin", "up_food"})

NORMAL_RULES = [
    ("open_store", "open_store_click", None),
    ("close", "close", None),
    ("gray_max", "gray_max", None),
    ("gray_coin", "gray_coin", None),
    ("up_food", "upgrade_food", FOOD),

    ("plane", "plane", RENOVATE),
    ("build", "click", RENOVATE),
    ("delivery", "delivery", DELIVERY),
    ("helper", "helper", HELPER),
    ("upgrade", "upgrade", UPGRADE),
    ("new_point", "new_point", NEW_POINT),
    ("box", "open_box", None),
    ("food", "food", FOOD),
]

RENOVATE_RULES = [
    ("renovate", "renovate_click", NORMAL),
    ("fly", "renovate_click", NORMAL),
]

DELIVERY_RULES = [
    ("accept_delivery", "accept_delivery", NORMAL),
    ("close", "close", NORMAL),
]

HELPER_RULES = [
    ("invite_helper", "invite_helper", NORMAL),
    ("close", "close", NORMAL),
]

# up_upgrade permanece em UPGRADE de propósito: no próximo
# frame procuramos outro item para evoluir. Só saímos da
# tela quando não houver mais nenhum.
UPGRADE_RULES = [
    ("up_upgrade", "upgrade_item", None),
    ("close", "close", NORMAL),
]

# Caixa e painel de upgrade não precisam da pausa longa reservada ao
# fluxo de food: depois do toque, a varredura pode seguir no ritmo normal.
FAST_EXPLORATION_ACTIONS = {"open_box", "upgrade", "upgrade_item"}

STATE_RULES = {
    NORMAL: NORMAL_RULES,
    RENOVATE: RENOVATE_RULES,
    DELIVERY: DELIVERY_RULES,
    HELPER: HELPER_RULES,
    UPGRADE: UPGRADE_RULES,

    # FOOD e NEW_POINT têm espera própria depois do press,
    # então são tratados em handler dedicado. As categorias
    # ficam aqui só para o filtro do detector.
    FOOD: [
        ("gray_max", "gray_max", None),
        ("gray_coin", "gray_coin", None),
        ("while_up_food", None, None),
        ("up_food", "upgrade_food", None),
    ],
    NEW_POINT: [
        ("up_food", "new_point_click", None),
    ],
}


class StateMachine:

    # Mantidos como atributos de classe por compatibilidade
    # com quem referenciava StateMachine.NORMAL.
    NORMAL = NORMAL
    RENOVATE = RENOVATE
    FOOD = FOOD
    NEW_POINT = NEW_POINT
    UPGRADE = UPGRADE
    DELIVERY = DELIVERY
    HELPER = HELPER

    def __init__(self, action_manager, recorder=None, detector=None):

        self.action_manager = action_manager

        # Gravador do dataset de treino. None = não grava.
        self.recorder = recorder
        self.detector = detector

        self._state_rules = dict(STATE_RULES)
        if not DELIVERY_ENABLED:
            self._state_rules[NORMAL] = [rule for rule in NORMAL_RULES if rule[0] != "delivery"]

        self.state = NORMAL
        self.state_entered = time.monotonic()

        self.last_action_time = 0.0
        self.action_latency = DurationMeter()
        self.last_meaningful_action_time = 0.0
        self.last_meaningful_action_wall = None
        self.action_cooldown = ACTION_COOLDOWN
        self.action_settle = ACTION_SETTLE

        # Espera própria do swipe, maior que a de um toque: um
        # toque mexe um painel, um swipe move a VISTA INTEIRA e
        # o jogo segue deslizando por inércia.
        self.swipe_settle = SWIPE_WAITING_TIME

        # A última ação foi um swipe?
        #
        # Guardado como BANDEIRA, e não como uma cópia do valor
        # do settle, de propósito: assim `machine.action_settle
        # = 0` continua desligando a espera de toque (é o que os
        # testes fazem) sem que exista um segundo número
        # desatualizado em algum lugar.
        self._last_was_swipe = False

        # Frame atual, guardado para o gravador do dataset.
        self._frame = None
        self._detections = []
        self._lag = 0.0

        # Quando o frame que gerou as detecções em mão foi
        # CAPTURADO (não quando chegou aqui).
        #
        # Sem isso o bot age duas vezes sobre a mesma tela: o
        # cooldown libera antes de existir um frame que mostre
        # o efeito da primeira ação. Ver _can_act.
        self._frame_time = None

        # Quantas vezes esperou frame novo, para não encher o
        # log com uma linha por quadro.
        self._waited_warned = 0.0

        # Cada toque espera a primeira confirmação de while_up_food.
        self.up_food_wait_start = None
        self.while_up_food_seen_at = None
        self._while_up_food_position = None
        self._food_press_attempts = 0

        # Item de "food" atual, esperando up_food. Guardado aqui (e
        # não só na detecção local) porque _wait_or_give_up precisa
        # dele para saber QUAL item ignorar ao desistir.
        self._food_target = None
        self._food_recovering = False

        # Itens indisponíveis ou que esgotaram as tentativas de upgrade.
        # São ignorados até o próximo swipe real, que muda a posição na tela.
        self._ignored_food = []

        # Última desistência (item + quantas vezes seguidas), para
        # saber se a PRÓXIMA é no mesmo item ou um recomeço.
        self._food_fail_target = None
        self._food_fail_count = 0

        # Conta do start, não da primeira reforma confirmada: o primeiro
        # trecho também é informação.
        self.cycle_at = time.monotonic()
        self.cycle_last = None
        self.cycle_count = 0
        self._renovate_origin = None

        # Uma fase começa quando o avião é pressionado. Só a próxima
        # pressão no avião fecha a duração anterior.
        self.phase_started_at = None
        self.phase_started_wall = None
        self.phase_last = None
        self.phase_history = []
        self._phase_sequence = 0

        # Contado em _act (único ponto por onde ação sai);
        # contar em _apply_rules incluiria tentativa barrada por
        # cooldown/worker ocupado. Por categoria e por ação
        # porque são perguntas diferentes: `fly` é categoria
        # (voos), `upgrade_item` é ação (cliques de upgrade).
        self.category_counts = Counter()
        self.action_counts = Counter()

        self.last_action = None
        self.last_action_at = None

        # Ritmo normal: um swipe a cada tanto, enquanto não
        # aparecer nada.
        self.exploration_delay = EXPLORATION_DELAY

        # Depois de ACHAR algo, a exploração é ADIADA por este
        # tanto — não cancelada.
        self.exploration_action_delay = (
            EXPLORATION_DELAY_AFTER_ACTION
        )

        # De quando se conta a espera do próximo swipe: o
        # último swipe, ou a última vez que algo foi achado.
        self.explore_anchor = time.monotonic()

        # O âncora veio de um "achou"?
        #
        # Guardado como BANDEIRA, e o intervalo derivado dela na
        # hora — não uma cópia do número. É o que mantém
        # `machine.exploration_delay = 0` funcionando (os testes
        # usam isso) sem existir um segundo valor guardado que
        # possa ficar desatualizado. Mesmo padrão do
        # _last_was_swipe.
        self.explore_found = False

        # Ciclo de varredura: 5 swipes para um lado, 5 para o
        # outro, indefinidamente. A contagem NÃO zera quando o
        # bot acha algo — zerava antes, e o efeito era varrer
        # sempre o mesmo pedaço da tela (quase todo swipe revela
        # algum alvo, então a volta nunca fechava e a metade
        # distante do restaurante nunca era visitada).
        self.swipe_direction = SWIPE_START_DIRECTION
        self.swipe_count = 0
        self.max_swipes = MAX_SWIPES

        # Evita repetir o aviso de detecção velha a cada frame.
        self._stale_warned = 0.0

        # Detecta ação que repete sem resolver nada.
        self._last_action = None
        self._repeat_count = 0

        # Tentativas consecutivas de fechar algo. Sobe a escada
        # de escalonamento em vez de repetir o que não funcionou.
        self._dismiss_attempts = 0

        # Quantas vezes já precisou rolar para escapar.
        self._dismiss_rounds = 0

    def wanted_categories(self):
        """Categorias do estado atual, em ordem de prioridade — filtro do detector (~264ms → ~16ms por passada em UPGRADE)."""

        if self.state == FOOD:
            button = "while_up_food" if self.up_food_wait_start is not None else "up_food"
            return ["gray_max", "gray_coin", button]

        rules = self._state_rules.get(self.state, self._state_rules[NORMAL])

        categories = []

        for category, _, _ in rules:

            if category not in categories:

                categories.append(category)

        # Fora de NORMAL, ainda queremos ver o "X" (saída de
        # emergência de qualquer modal). No FIM da lista: é rede
        # de segurança, não prioridade — onde importa de verdade
        # ele já está nas regras, na posição certa.
        if "close" not in categories:

            categories.append("close")

        return categories

    def resume_after_pause(self, duration):
        """Desconta a pausa dos prazos sem perder o estado do jogo."""
        self.state_entered += duration
        self.explore_anchor += duration
        self.cycle_at += duration
        if self.up_food_wait_start is not None:
            self.up_food_wait_start += duration
        if self.while_up_food_seen_at is not None:
            self.while_up_food_seen_at += duration
        self._frame = None
        self._frame_time = None
        self._detections = []

    def confirm_game_visible(self):
        """Renova a inatividade sem registrar uma ação ou amostra de treino."""
        self.last_meaningful_action_time = time.monotonic()
        self.last_meaningful_action_wall = time.time()

    def interrupt_food_press(self):
        if self.state != FOOD or self.up_food_wait_start is None:
            return True
        return self._act("release_food_press", None, NORMAL)

    def _food_confirmation_time(self):
        if self.while_up_food_seen_at is not None:
            return self.while_up_food_seen_at
        return max(self.up_food_wait_start, getattr(self.action_manager, "last_food_touch_at", 0.0))

    def check_food_timeout(self):
        if self.state != FOOD:
            return
        if self.up_food_wait_start is None:
            self._timed_out()
            return

        now = time.monotonic()
        elapsed = now - self._food_confirmation_time()
        if elapsed < UPGRADE_FOOD_MAX_HOLD:
            return

        target = self._food_target
        retry = self._food_press_attempts < FOOD_MAX_ATTEMPTS
        if not self._act("release_food_press", None, None if retry else NORMAL):
            return

        logger.warning(t("messages.food_upgrade_confirmation_missing"), elapsed)
        if retry:
            self.up_food_wait_start = None
            self.while_up_food_seen_at = None
            self._while_up_food_position = None
            self.state_entered = self.last_action_time
        else:
            self._food_recovering = True
            if target is not None:
                self._register_food_failure(target)

    def update(
        self,
        detections,
        lag=0.0,
        frame=None,
        frame_time=None,
    ):

        self._frame = frame
        self._detections = detections

        # Antes de qualquer return: é aqui que a ação anterior
        # recebe veredito, mesmo nos frames em que o bot não age.
        if self.recorder is not None:

            self.recorder.observe(
                frame,
                detections,
                frame_time,
                self.state,
            )

        # O timestamp original evita que tempo gasto entre a leitura
        # do worker e este update faça um frame antigo parecer novo.
        now = time.monotonic()
        self._frame_time = (
            now - lag if frame_time is None else frame_time
        )
        self._lag = max(0.0, now - self._frame_time)

        # Detecção velha: clicar com base num frame antigo
        # acerta onde o objeto ESTAVA.
        if (
            MAX_DETECTION_AGE is not None
            and self._lag > MAX_DETECTION_AGE
        ):

            self.check_food_timeout()
            now = time.monotonic()

            if now - self._stale_warned > 5.0:

                logger.warning(
                    t("messages.stale_detections"),
                    self._lag * 1000,
                    MAX_DETECTION_AGE * 1000,
                )

                self._stale_warned = now

            return

        if self._timed_out(detections):
            return

        if self.state == FOOD:

            self._food(detections)

        elif self.state == NEW_POINT:

            self._new_point(detections)

        else:

            if (
                self._food_recovering and self.state == NORMAL and detections
                and self._can_act() and self._find(detections, "up_food") is None
            ):
                self._food_recovering = False

            acted = self._apply_rules(
                detections,
                self._state_rules.get(self.state, self._state_rules[NORMAL]),
            )

            if not acted and any(item.get("_search_incomplete") for item in detections):
                request_scan = getattr(self.detector, "request_full_scan", None)
                if request_scan is not None:
                    request_scan()
                    return

            # Só NORMAL explora: nos outros estados estamos
            # dentro de um painel, e swipe atrapalharia.
            if self.state == NORMAL and (
                not SWIPE_WAIT_FOR_NO_ACTION or not acted
            ):

                self._explore_screen()

    def _apply_rules(self, detections, rules):
        """Executa a 1ª regra cuja categoria apareça; devolve True se achou algo (mesmo que a ação seja barrada por cooldown), pois achar já significa que não estamos perdidos."""

        for prioridade, (category, action, next_state) in enumerate(
            rules,
            start=1,
        ):

            detection = self._find(detections, category)

            if detection is None:
                continue

            if action == "upgrade_food" and self._food_recovering:
                action, next_state = "dismiss", None

            # Em DEBUG, mostra qual prioridade venceu e o que
            # estava na tela junto. É o que responde "por que
            # clicou nisso e não naquilo".
            if logger.isEnabledFor(logging.DEBUG):

                na_tela = " ".join(
                    f"{d['category']}({d['confidence']:.2f})"
                    for d in detections
                )

                logger.debug(
                    t("messages.action_priority"),
                    self.state,
                    prioridade,
                    len(rules),
                    category,
                    action,
                    na_tela or t("messages.nothing"),
                )

            if action != "food":

                self._delay_exploration(
                    long=action not in FAST_EXPLORATION_ACTIONS
                )

            self._act(
                action,
                detection,
                next_state,
            )

            return True

        return False

    def _act(self, action, detection, next_state=None):
        """Único lugar do projeto que dispara ação e troca estado."""

        if action != "release_food_press" and not self._can_act():
            return False

        dismiss_before = (self._dismiss_attempts, self._dismiss_rounds)
        action = self._escalate(action)

        if not self.action_manager.execute(action, detection):

            # Worker ocupado: tenta no próximo frame.
            self._dismiss_attempts, self._dismiss_rounds = dismiss_before
            return False

        confidence = (
            detection["confidence"]
            if detection
            else 0.0
        )

        logger.info(
            t("messages.detection_log"),
            self.state,
            action,
            confidence,
        )

        self.last_action_time = time.monotonic()
        if detection is not None and self._frame_time:
            self.action_latency.add(max(0.0, self.last_action_time - self._frame_time))

        # `scroll_bottom` é seis swipes seguidos: move a vista
        # mais que qualquer swipe solto, e por isso merece a
        # espera longa igual. Um toque comum fica na curta.
        self._last_was_swipe = action in VIEW_MOVING_ACTIONS

        # Swipe real: itens ignorados podem estar em posição
        # diferente agora, ou terem saído de tela. Vale a pena
        # tentar de novo.
        if self._last_was_swipe:
            self._reset_food_tracking()

        # Mesmo raciocínio do ciclo, abaixo: só conta o que
        # realmente saiu.
        self.action_counts[action] += 1

        if detection:
            self.category_counts[detection["category"]] += 1

        self.last_action = action
        self.last_action_at = self.last_action_time

        # build/plane apenas abre a tela de reforma. O ciclo só existe
        # depois de o botão renovate/fly ter sido pressionado.
        if (
            action == "renovate_click"
            and self.state == RENOVATE
            and self._renovate_origin is not None
        ):
            self._mark_cycle(self._renovate_origin)
            self._renovate_origin = None

        if (
            action == "renovate_click"
            and detection is not None
            and detection["category"] == "fly"
        ):
            self._mark_flight_phase()

        if (
            action == "renovate_click"
            and detection is not None
            and detection["category"] in ("fly", "renovate")
            and self.detector is not None
        ):
            self.detector.reset_prioridades()

        self._count_repeat(action)

        if self.detector is not None and detection is not None:
            self.detector.learn_action(self._frame, detection)

        self._record(action, detection)

        # O guardião só pode abrir/reabrir o jogo após inatividade total:
        # swipe também é atividade e reinicia o prazo de segurança.
        self.last_meaningful_action_time = self.last_action_time
        self.last_meaningful_action_wall = time.time()

        if (
            next_state == RENOVATE
            and detection is not None
            and detection["category"] in CYCLE_CATEGORIES
        ):
            self._renovate_origin = detection["category"]

        if next_state is not None and next_state != self.state:

            self._enter(next_state)

        if action == "upgrade_food":
            self.up_food_wait_start = self.last_action_time
            self.while_up_food_seen_at = None
            self._while_up_food_position = None
            self._food_press_attempts += 1

        # Guarda o item para a recuperação caso o upgrade trave.
        if action == "food":
            self._food_target = detection

        return True

    def _record(self, action, detection):
        """Entrega ao gravador a ação que ACABOU de sair; chamado de dentro de _act pois é o único ponto onde se sabe que ela não foi barrada por cooldown ou worker ocupado."""

        if self.recorder is None:
            return

        if self._frame is None:
            return

        self.recorder.on_action(
            action=action,

            # swipe_* não está em ACTION_TABLE: é a exploração,
            # que chama o ActionManager por outro caminho.
            action_kind=(
                "swipe"
                if action.startswith("swipe_")
                else self.action_manager.kind_of(action)
            ),
            detection=detection,

            # Ponto tocado no espaço da IMAGEM gravada.
            # None para o swipe: não é um toque pontual.
            click=(
                None
                if action.startswith("swipe_")
                else self.action_manager.target_frame(
                    action,
                    detection,
                )
            ),

            state=self.state,
            frame=self._frame,
            detections=self._detections,
            lag=self._lag,
            cycle_count=self.cycle_count,
        )

    def _mark_cycle(self, category):

        agora = time.monotonic()

        duracao = agora - self.cycle_at

        self.cycle_count += 1

        logger.info(
            t("messages.cycle_completed"),
            self.cycle_count,
            category,
            formata_duracao(duracao),
            (
                t("messages.previous_cycle", duration=formata_duracao(self.cycle_last))
                if self.cycle_last is not None
                else t("messages.since_start")
            ),
        )

        self.cycle_last = duracao
        self.cycle_at = agora

    def cycle_stats(self):
        """(tempo_corrido, ultimo_ciclo, quantos) para o HUD; último ciclo só existe após a primeira reforma confirmada."""

        return (
            time.monotonic() - self.cycle_at,
            self.cycle_last,
            self.cycle_count,
        )

    def _mark_flight_phase(self):
        now = time.monotonic()

        if self.phase_started_at is not None:
            duration = now - self.phase_started_at
            self._phase_sequence += 1
            self.phase_last = duration
            self.phase_history.append({
                "id": self._phase_sequence,
                "duration": duration,
                "started_at": self.phase_started_wall,
                "ended_at": time.time(),
            })
            del self.phase_history[:-PHASE_HISTORY_LIMIT]
            logger.info(
                t("messages.phase_completed"),
                self._phase_sequence,
                formata_duracao(duration),
            )

        self.phase_started_at = now
        self.phase_started_wall = time.time()

    def summary(self):
        """O que interessa a quem olha a tela, num dict — nomes de negócio (voos, reformas), não de código."""

        return {
            "estado": self.state,
            "acao": self.last_action,
            "acao_ha": (
                None
                if self.last_action_at is None
                else time.monotonic() - self.last_action_at
            ),

            # `fly` é o botão do avião na tela de reforma; é ele
            # que efetivamente muda de restaurante.
            "voos": self.category_counts.get("fly", 0),

            # Só sobe após o toque em renovate/fly. build/plane por si só
            # podem ser uma detecção errada ou uma tela que não abriu.
            "reformas": self.cycle_count,

            # Só existe após o primeiro fly desta sessão. O painel usa a
            # lista para montar um histórico persistente por dispositivo.
            "fase_atual": (
                None
                if self.phase_started_at is None
                else time.monotonic() - self.phase_started_at
            ),
            "fase_ultima": self.phase_last,
            "historico_fases": list(self.phase_history),

            "acoes": sum(self.action_counts.values()),
        }

    def _escalate(self, action):
        """Escada de fechamento: N tentativas no ponto fixo, depois rola até o fim e tenta de novo — o ponto pode ser o que ABRE o painel, então tocar nele às vezes reabre em vez de fechar; não há BACK neste jogo."""

        if action not in DISMISS_ACTIONS:

            # Ação normal: progresso, zera a escada.
            self._dismiss_attempts = 0
            self._dismiss_rounds = 0

            return action

        self._dismiss_attempts += 1

        if (
            self._dismiss_attempts
            <= DISMISS_ATTEMPTS_BEFORE_SCROLL
        ):
            return action

        # Estourou as tentativas no ponto: rola e reinicia a
        # contagem, para tentar o ponto de novo depois.
        self._dismiss_attempts = 0
        self._dismiss_rounds += 1

        logger.warning(
            t("messages.dismiss_retry_limit"),
            action,
            DISMISS_ATTEMPTS_BEFORE_SCROLL,
            self._dismiss_rounds,
        )

        return "scroll_bottom"

    def _count_repeat(self, action):
        """Avisa quando a mesma ação repete sem levar a nada (sintoma típico: ponto de dispensa que não fecha o painel)."""

        if action != self._last_action:

            self._last_action = action
            self._repeat_count = 1

            return

        self._repeat_count += 1

        if self._repeat_count % REPEATED_ACTION_WARNING:
            return

        logger.warning(
            t("messages.repeated_action"),
            action,
            self._repeat_count,
            self.state,
        )

    def frame_floor(self):
        """Instante mínimo de captura do frame, compartilhado com o VisionWorker."""

        # Espera de entrada independe da última ação: uma tela
        # que abriu com animação não fica pronta só porque o
        # toque assentou (sem isto, upgrade era fechado ainda na
        # animação, quando só o "X" já casava). O `if` evita que
        # um estado SEM espera de entrada barre por empate o
        # primeiro frame de idade zero (piso == state_entered).
        entrada = STATE_ENTRY_SETTLE.get(self.state, 0.0)

        piso = (
            self.state_entered + entrada
            if entrada
            else 0.0
        )

        if not self.last_action_time:
            return piso

        base = max(
            self.last_action_time,
            getattr(
                self.action_manager,
                "last_finished_at",
                0.0,
            ),
        )

        settle = (
            self.swipe_settle
            if self._last_was_swipe
            else self.action_settle
        )

        return max(piso, base + settle)

    def _can_act(self):

        # Ação em andamento (ex.: long press de 4 s) precisa
        # terminar antes da próxima.
        if self.action_manager.is_busy():
            return False

        agora = time.monotonic()

        if agora - self.last_action_time < self.action_cooldown:
            return False

        # O cooldown não basta: com o detector atrasado, a
        # detecção em mão pode vir de frame ANTERIOR à última
        # ação (sintoma: duplo toque reabrindo painel — o ponto
        # de dispensa costuma ser também o que abre). A condição
        # certa é causal (frame posterior ao FIM da ação, ver
        # frame_floor), não temporal — um cooldown maior só
        # atrasaria o mesmo problema com um detector mais lento.
        piso = self.frame_floor()

        if (
            self._frame_time is not None
            and piso
            and self._frame_time <= piso
        ):

            if (
                logger.isEnabledFor(logging.DEBUG)
                and agora - self._waited_warned > 1.0
            ):

                logger.debug(
                    t("messages.awaiting_action_frame"),
                    self.state,
                    (
                        t("messages.swipe_action")
                        if self._last_was_swipe
                        else t("messages.generic_action")
                    ),
                    (piso - self._frame_time) * 1000,
                )

                self._waited_warned = agora

            return False

        return True

    def _enter(self, state):

        if state == self.state:
            return

        previous_state = self.state

        logger.info(
            t("messages.transition_log"),
            self.state,
            state,
        )

        self.state = state
        self.state_entered = time.monotonic()

        # Variáveis locais do estado anterior não vazam
        # para o próximo.
        self.up_food_wait_start = None
        self.while_up_food_seen_at = None
        self._while_up_food_position = None
        self._food_press_attempts = 0
        if previous_state == FOOD:
            self._food_target = None
        if previous_state == RENOVATE and state != RENOVATE:
            self._renovate_origin = None

        # Trocar de estado é progresso: as contagens zeram.
        self._last_action = None
        self._repeat_count = 0
        self._dismiss_attempts = 0
        self._dismiss_rounds = 0

        if state != FOOD and previous_state != FOOD:

            self._delay_exploration(
                long=state != UPGRADE and previous_state != UPGRADE
            )

    def _timed_out(self, detections=None):

        # Enquanto ainda houver um botão de upgrade, o painel está útil.
        # Não importa há quanto tempo foi aberto: sair por timeout aqui
        # deixaria upgrades visíveis sem serem pressionados.
        if self.state == UPGRADE and self._find(detections or [], "up_upgrade") is not None:
            return False

        # Um toque ativo tem os prazos próprios de check_food_timeout().
        if self.state == FOOD:
            if self.up_food_wait_start is not None:
                return False
            if any(item["category"] in FOOD_PANEL_CATEGORIES for item in (detections or [])):
                return False

        timeout = STATE_TIMEOUTS.get(self.state)

        if timeout is None:
            return False

        elapsed = time.monotonic() - self.state_entered

        if elapsed < timeout:
            return False
        if self.state == FOOD and (detections is None or not self._can_act()):
            return True

        logger.warning(
            t("messages.state_timeout"),
            self.state,
            elapsed,
        )

        if self.state == FOOD:
            target = self._food_target
            if (
                self._act("dismiss", None, NORMAL)
                and target is not None
                and not self._last_was_swipe
            ):
                self._register_food_failure(target)
            return True

        if self.state == RENOVATE:
            close = self._find(detections or [], "close")
            if close is not None:
                # Sem botão de reforma, fecha o painel antes de liberar a
                # máquina para outros itens da tela.
                return self._act("close", close, NORMAL)

        self._enter(NORMAL)

        return True

    def _food(self, detections):
        # O primeiro frame que confirma o toque precisa vir depois do DOWN.
        if not self._can_act():
            self.check_food_timeout()
            return

        # Os sinais cinza encerram o toque antes de qualquer nova tentativa
        # de pressionar o botão de comida.
        for categoria, acao in (
            ("gray_max", "gray_max"),
            ("gray_coin", "gray_coin"),
        ):

            deteccao = self._find(detections, categoria)

            if deteccao is not None:

                target = self._food_target
                if (
                    self._act(acao, deteccao, NORMAL)
                    and target is not None
                    and not self._last_was_swipe
                ):
                    self._ignored_food.append(target)
                    self._food_fail_target = None
                    self._food_fail_count = 0

                return

        if self.up_food_wait_start is not None:
            indicator = self._find(detections, "while_up_food")
            if indicator is not None:
                self._confirm_food_progress(indicator)
            self.check_food_timeout()
            return

        up_food = self._find(detections, "up_food")

        if up_food is not None:

            if self._act("upgrade_food", up_food):

                self._delay_exploration()

            return

        self._wait_or_give_up()

    def _confirm_food_progress(self, indicator):
        position = (
            indicator["x"] + indicator["width"] // 2,
            indicator["y"] + indicator["height"] // 2,
        )
        previous = self._while_up_food_position
        if previous is not None and all(
            abs(current - old) <= FOOD_INDICATOR_POSITION_TOLERANCE
            for current, old in zip(position, previous)
        ):
            return

        confirmed_at = self._food_confirmation_time()
        if (
            self._frame_time > confirmed_at
            and time.monotonic() - confirmed_at < UPGRADE_FOOD_MAX_HOLD
            and self.action_manager.confirm_food_press(self._frame_time)
        ):
            self.while_up_food_seen_at = self._frame_time
            self._while_up_food_position = position

    def _new_point(self, detections):
        """Igual ao FOOD, mas basta um clique para liberar — não é long press."""

        unlock_food = self._find(detections, "up_food")

        if unlock_food is not None:

            self._delay_exploration()

            if self._act("new_point_click", unlock_food):

                self.up_food_wait_start = time.monotonic()

            return

        self._wait_or_give_up()

    def _wait_or_give_up(self):
        """Tela pode demorar para atualizar após agir; espera UP_FOOD_WAIT antes de desistir."""

        if self.up_food_wait_start is None:
            return

        elapsed = time.monotonic() - self.up_food_wait_start

        if elapsed < UP_FOOD_WAIT:
            return

        logger.info(
            t("messages.food_upgrade_missing"),
            UP_FOOD_WAIT,
        )

        if self.state == FOOD and self._food_target is not None:

            self._register_food_failure(self._food_target)
            self._food_target = None

        self._enter(NORMAL)

    def _register_food_failure(self, target):
        """Conta desistências SEGUIDAS no mesmo item (por IoU); ao chegar em FOOD_MAX_ATTEMPTS, ignora até o próximo swipe — antes disso, volta a NORMAL e deixa tentar de novo (pode ter sido só o up_food demorando a aparecer)."""

        if (
            self._food_fail_target is not None
            and self._iou(target, self._food_fail_target)
            >= FOOD_IGNORE_IOU
        ):
            self._food_fail_count += 1

        else:
            self._food_fail_count = 1

        self._food_fail_target = target

        if self._food_fail_count < FOOD_MAX_ATTEMPTS:
            return

        logger.warning(
            t("messages.food_upgrade_retry_limit"),
            FOOD_MAX_ATTEMPTS,
        )

        self._ignored_food.append(target)

        self._food_fail_target = None
        self._food_fail_count = 0

    def _reset_food_tracking(self):
        """Esquece itens ignorados e a contagem de tentativas — chamado a cada swipe real, que muda o que está na tela."""

        self._ignored_food = []
        self._food_recovering = False

        self._food_fail_target = None
        self._food_fail_count = 0

    def _find(self, detections, category):
        """Seleciona entre as detecções já aprovadas pelo detector."""

        if category == "up_upgrade":
            return min(
                (detection for detection in detections if detection["category"] == category),
                key=lambda detection: (detection["y"] + detection["height"] // 2, -detection["confidence"]),
                default=None,
            )

        for detection in detections:

            if detection["category"] != category:
                continue

            if category == "food" and self._is_ignored_food(
                detection
            ):
                continue

            return detection

        return None

    def _is_ignored_food(self, detection):
        """Verifica se o item ocupa uma área já ignorada nesta posição da tela."""

        return any(
            self._iou(detection, ignored) >= FOOD_IGNORE_IOU
            for ignored in self._ignored_food
        )

    @staticmethod
    def _iou(a, b):

        ax2 = a["x"] + a["width"]
        ay2 = a["y"] + a["height"]

        bx2 = b["x"] + b["width"]
        by2 = b["y"] + b["height"]

        inter_width = min(ax2, bx2) - max(a["x"], b["x"])
        inter_height = min(ay2, by2) - max(a["y"], b["y"])

        if inter_width <= 0 or inter_height <= 0:
            return 0.0

        intersection = inter_width * inter_height

        union = (
            a["width"] * a["height"]
            + b["width"] * b["height"]
            - intersection
        )

        return intersection / union

    def reset(self):

        self._enter(NORMAL)

        self.last_action_time = 0.0

        self._food_target = None
        self._reset_food_tracking()

    def _delay_exploration(self, long=True):
        """Adia o próximo swipe sem reiniciar o ciclo de varredura."""

        if not SWIPE_WAIT_FOR_NO_ACTION:
            return

        self.explore_anchor = time.monotonic()

        self.explore_found = long

    def exploration_interval(self):
        """Quanto esperar pelo próximo swipe: exploration_delay se nada foi achado, exploration_action_delay (maior) se sim — derivado de explore_found em vez de guardado."""

        return (
            self.exploration_action_delay
            if self.explore_found
            else self.exploration_delay
        )

    def _explore_screen(self):

        now = time.monotonic()

        if (
            now - self.explore_anchor
            < self.exploration_interval()
        ):
            return

        if not self._can_act():
            return

        logger.info(
            t("messages.explore_swipe"),
            self.swipe_direction,
            self.swipe_count + 1,
            self.max_swipes,
        )

        if not self.action_manager.swipe(
            self.swipe_direction
        ):
            return

        self.last_action_time = now

        # Volta ao RITMO normal: a partir daqui o próximo swipe
        # é em exploration_delay. Achar algo é o que troca isso
        # pelos 15 s (_delay_exploration).
        self.explore_anchor = now

        self.explore_found = False

        # A partir daqui vale SWIPE_WAITING_TIME, não
        # ACTION_SETTLE: a vista acabou de se mover inteira, e
        # nenhuma detecção de antes dela parar vale um toque.
        self._last_was_swipe = True

        # Swipe real: dá nova chance aos itens ignorados.
        self._reset_food_tracking()

        # A exploração não passa por _act, então precisa gravar
        # aqui. É decisão do bot como qualquer outra: "não achei
        # nada, rolo a tela" — e para o treino subir e descer são
        # rótulos diferentes, daí a direção ir no NOME.
        self._record(
            f"swipe_{self.swipe_direction}",
            None,
        )

        self.swipe_count += 1

        if self.swipe_count >= self.max_swipes:

            self.swipe_direction = (
                "down"
                if self.swipe_direction == "up"
                else "up"
            )

            self.swipe_count = 0
