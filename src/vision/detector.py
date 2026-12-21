"""Detector por template matching: 2-stage search, ROI/category filters, NMS."""

from pathlib import Path
from core.i18n import t
from functools import partial

import json
import math
import os
import queue
import re
import tempfile
import threading
import time

import cv2
import numpy as np

from core import config, log
from core.device_profiles import template_key
from core.metrics import DurationMeter, formata_duracao
from core.config import (
    CATEGORY_COLOR_THRESHOLDS,
    CATEGORY_MATCH_BUDGET,
    CATEGORY_ROIS,
    CATEGORY_SCAN_QUOTA,
    CATEGORY_THRESHOLDS,
    COARSE_MARGIN,
    COARSE_SCALE,
    COLOR_THRESHOLD,
    DETECTOR_DEBUG_INTERVAL,
    DETECTOR_DEBUG_MISSES,
    ESCALA_LIBERA_SECAS,
    ESCALA_ATIVA_TTL,
    ESCALA_UNICA_POR_TEMPLATE,
    LEARN_RESOLUTION_TEMPLATES,
    TEMPLATE_REFRESH_INTERVAL,
    TEMPLATE_DISCOVERY_INTERVAL,
    TEMPLATE_PERSIST_INTERVAL,
    MAX_DETECTION_AGE,
    TEMPLATES_WATCH_INTERVAL,
    MAX_MATCHES_PER_TEMPLATE,
    NMS_IOU,
    QUENTES_TTL,
    REFINE_SLACK,
    SHAPE_THRESHOLD,
    TEMPLATE_SCALE_BASIS,
    TEMPLATE_SCALE_STEPS,
    VISION_PRIORITY_STOP,
    COARSE_SCALE_MIN,
    COARSE_SCALE_STEP,
    REFERENCE_HEIGHT,
    REFERENCE_WIDTH,
    BATTERY_POLL_INTERVAL,
    BATTERY_WARNING_LEVEL,
    CYCLE_STALL_FACTOR,
    SHOW_BATTERY,
    SHOW_CYCLE_TIME,
    SHOW_DETECTION_LABELS,
    SHOW_DETECTION_LAG,
    SHOW_FPS,
)

logger = log.get("detector")


# Relativo ao arquivo, não ao cwd — não depende de rodar da raiz do repo.
SHARED_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
TEMPLATES_DIR = Path(config.DEVICE_TEMPLATE_DIR) if config.DEVICE_TEMPLATE_DIR else SHARED_TEMPLATES_DIR

# Templates comuns a todo device. Pastas irmãs desta, nomeadas "LARGURAxALTURA"
# (na resolução real do frame, sem normalizar orientação), guardam extras/
# overrides só daquele device — mescladas com estas em runtime.
DEFAULT_TEMPLATES_DIR = SHARED_TEMPLATES_DIR / "default"

# Capturas manuais fora da resolução de referência (tools/template_selector.py):
# ficam aqui, cruas, sem entrar no default nem em nenhuma resolução — não são
# carregadas em runtime.
FALLBACK_SELECTOR_DIR = TEMPLATES_DIR / "default_selector"

# Abaixo deste tamanho a redução destrói o template.
MIN_COARSE_SIDE = 12
_REFRESH_FRAME = object()
_LEARN_CANDIDATE = object()


class Detector:

    def __init__(
        self,
        threshold=SHAPE_THRESHOLD,
        color_threshold=COLOR_THRESHOLD,
        category_thresholds=None,
        category_rois=None,
        block_regions=None,
        coarse_scale=COARSE_SCALE,
        coarse_margin=COARSE_MARGIN,
        learn_resolution_templates=None,
        layout_only=False,
    ):
        self.layout_only = layout_only
        self.learn_resolution_templates = (
            LEARN_RESOLUTION_TEMPLATES
            if learn_resolution_templates is None
            else learn_resolution_templates
        )

        # Similaridade do formato/padrão
        self.threshold = threshold

        # Similaridade das cores
        self.color_threshold = color_threshold
        self.item_thresholds = dict(config.ITEM_THRESHOLDS)

        self.category_thresholds = (
            CATEGORY_THRESHOLDS
            if category_thresholds is None
            else category_thresholds
        )

        self.category_rois = (
            CATEGORY_ROIS
            if category_rois is None
            else category_rois
        )

        self.block_regions = tuple(
            tuple(region)
            for region in (config.BLOCK_REGIONS if block_regions is None else block_regions)
        )

        self.coarse_scale = coarse_scale
        self.coarse_margin = coarse_margin

        self.templates = []

        # Índice por categoria: com filtro de estado a passada olha 2 categorias, não 43.
        self.by_category = {}

        # Templates são reescalados para o frame (1x por resolução), não o
        # inverso: evita letterbox do frame inteiro e conversão de coordenada
        # por passada.
        self._scaled_cache = {}

        # Defaults reescalados, separados do merge acima: um template
        # aprendido invalida o merge daquela resolução, e sem este cache
        # isso obrigaria reescalar todos os defaults no frame seguinte.
        self._defaults_cache = {}
        self._default_variants_cache = {}
        self._defaults_selection = {}
        self._prefer_active_scale = False

        # ROI em pixels por (categoria, largura, altura).
        self._roi_cache = {}

        # (resolução, categoria) -> {nome: (escala, confiança, quando, vistos)}.
        # Após a calibração, a passada olha só a variante vencedora.
        self._escala_ativa = {}

        # (resolução, categoria) -> passadas dadas, para rotacionar a fila
        # dos templates frios quando há um teto de busca.
        self._sonda = {}

        # (resolução, categoria) -> passadas completas seguidas sem detecção.
        # Ao chegar em ESCALA_LIBERA_SECAS as escalas travadas da categoria
        # são soltas, e a sonda volta a procurar a vencedora.
        self._secas = {}

        # (resolução, categoria) -> {nome_base: instante do último match}.
        # Ordena a fila da categoria: quem bateu há pouco vem primeiro.
        self._quentes = {}
        self._limpar_prioridades = threading.Event()
        self._full_scan_requested = threading.Event()

        # Ordem já montada por (resolução, categoria) e a versão do conjunto
        # quente que a gerou — reordenar 86 templates a cada frame custaria
        # mais que os matches que a ordem economiza.
        self._ordem_cache = {}
        self._quentes_versao = 0

        # Categorias cuja última passada foi cortada pelo teto de detecções:
        # _report_misses não pode chamar de "não detectado" o que não foi
        # olhado, e o HUD não pode dizer que procurou tudo.
        self.last_total = 0
        self._parciais = set()

        # Sobe a cada override commitado ou reload: quem calculou um merge
        # fora do lock confere antes de publicá-lo.
        self._overrides_versao = 0

        # Templates extras/override por device: (frame_width, frame_height) ->
        # {categoria: [template]}. Carregados 1x do disco, sem reescala (já
        # nasceram na resolução do device).
        self._resolution_templates = {}

        # Fidelidade do melhor recorte validado para cada identidade.
        self._fidelity = {}
        self._persisted_fidelity = {}
        self._learned_sequence = {}
        self._last_template_persist = {}
        self._dirty_templates = {}
        self._defaults_generation = 0
        self._learn_writing = False

        # Protege _fidelity/_resolution_templates/_scaled_cache de corrida
        # entre a thread de visão (detect) e a thread de aprendizado.
        self._learn_lock = threading.Lock()

        # Uma entrada por identidade pendente mantém o melhor recorte sem
        # acumular cópias enquanto a thread de aprendizado grava em disco.
        self._learn_queue = queue.Queue()
        self._learn_queue_lock = threading.Lock()
        self._learn_pending = {}
        self._learn_stopping = False
        self._learn_sequence = 0
        self._refresh_frame = None
        self._refresh_pending = False
        self._refresh_started_at = None
        self._refresh_context = None
        self._refresh_context_sequence = 0
        self._discovery_missing = True
        self._refresh_scanner = None
        self.discovery_duration = DurationMeter()
        self.discovery_progress = (0, 0)
        # Última passada do atualizador, mantida apenas em memória para a
        # prévia web. Não participa da decisão do bot nem grava imagens.
        self._refresh_preview = None

        self._learn_thread = threading.Thread(
            target=self._learn_worker,
            name="template-learner",
            daemon=True,
        )

        if self.learn_resolution_templates:
            self._learn_thread.start()

        # (mtime mais recente, total de .png) na última checagem — permite
        # notar template novo/editado na pasta sem reiniciar o bot.
        self._templates_signature_cache = None
        self._templates_checked_at = 0.0

        # Templates olhados na última passada.
        self.last_searched = 0

        # Resolução do último frame analisado: o draw() recebe o frame já
        # reduzido para a janela e não teria como saber a original.
        self._last_frame_size = None

        # Só populado com DETECTOR_DEBUG_MISSES ligado (custo: 1 bool por
        # match). Distingue "não detectou" de "detectou e o threshold
        # cortou" — correções opostas com o mesmo sintoma (bot parado).
        self._best = {}
        self._best_color = {}

        self._debug_category = None
        self._debug_at = 0.0

        # Relatório em texto para o painel: com o painel ligado o console
        # fica em WARNING e o log INFO não aparece.
        self._miss_text = ""
        self._miss_at = 0.0

        self.load_templates()

    def stop(self, timeout=5.0):
        """Drena o aprendizado pendente após a visão parar e encerra a thread."""

        with self._learn_queue_lock:

            if not self._learn_stopping:
                self._learn_stopping = True
                self._refresh_frame = None
                self._refresh_pending = False
                self._refresh_preview = None
                if self._learn_thread.ident is not None:
                    self._learn_queue.put_nowait(None)

        if self._learn_thread.is_alive():
            self._learn_thread.join(timeout=timeout)

        stopped = not self._learn_thread.is_alive()

        if not stopped:
            logger.warning(t("messages.learning_still_stopping"), timeout)

        if stopped:
            self._flush_dirty_templates()

        return stopped

    def _coarse_scale_for(self, smallest_side):
        """Menor escala com MIN_COARSE_SIDE de lado; arredonda para cima na grade (opção mais segura)."""

        if smallest_side <= 0:
            return self.coarse_scale

        exata = MIN_COARSE_SIDE / smallest_side

        na_grade = (
            math.ceil(exata / COARSE_SCALE_STEP)
            * COARSE_SCALE_STEP
        )

        # round() evita 0.15000000000000002 virar chave duplicada no cache de escalas.
        return round(
            min(
                self.coarse_scale,
                max(COARSE_SCALE_MIN, na_grade),
            ),
            4,
        )

    def load_templates(self):

        with self._learn_lock:
            self._load_templates_locked()

    def _load_templates_locked(self, manter_defaults=False):
        """Corpo de load_templates() protegido pelo lock — a thread de
        aprendizado também muda _resolution_templates/_fidelity.

        manter_defaults: os .png da pasta default não mudaram, só os de
        alguma resolução. Reler os defaults e reescalar todas as variantes
        neste caso custaria ~1400 cv2.resize dentro do detect(), na thread
        de visão, a cada template aprendido."""

        self._scaled_cache.clear()
        self._ordem_cache.clear()
        self._resolution_templates.clear()
        self._fidelity.clear()
        self._persisted_fidelity.clear()

        self._overrides_versao += 1

        if not manter_defaults:

            self._defaults_generation += 1

            self.templates.clear()
            self.by_category.clear()
            self._defaults_cache.clear()
            self._default_variants_cache.clear()
            self._defaults_selection.clear()
            self._escala_ativa.clear()
            self._sonda.clear()
            self._secas.clear()
            self._quentes.clear()

        if not TEMPLATES_DIR.exists():

            logger.error(
                t("messages.template_folder_missing"),
                TEMPLATES_DIR,
            )

            self._templates_signature_cache = (
                (0.0, 0),
                (0.0, 0),
            )
            self._templates_checked_at = time.monotonic()

            return

        if not manter_defaults:

            self.templates = self._load_category_dirs(
                DEFAULT_TEMPLATES_DIR,
                origin="default",
            )

            for template in self.templates:

                self.by_category.setdefault(
                    template["category"],
                    [],
                ).append(template)

        resolution_dirs = list(TEMPLATES_DIR.iterdir())
        if config.DEVICE_TEMPLATE_DIR and TEMPLATES_DIR != SHARED_TEMPLATES_DIR and SHARED_TEMPLATES_DIR.is_dir():
            resolution_dirs = list(SHARED_TEMPLATES_DIR.iterdir()) + resolution_dirs
        for resolution_dir in resolution_dirs:

            if (
                not resolution_dir.is_dir()
                or resolution_dir in (
                    DEFAULT_TEMPLATES_DIR,
                    FALLBACK_SELECTOR_DIR,
                )
            ):
                continue

            resolucao = self._parse_resolution_dir_name(
                resolution_dir.name
            )

            if resolucao is None:

                logger.warning(
                    t("messages.invalid_template_folder"),
                    resolution_dir.name,
                )

                continue

            extras = self._load_category_dirs(
                resolution_dir,
                origin="override",
            )

            por_categoria = {}

            for template in extras:

                por_categoria.setdefault(
                    template["category"],
                    [],
                ).append(template)

            if por_categoria:

                existing = self._resolution_templates.setdefault(resolucao, {})
                for category, items in por_categoria.items():
                    merged = {self._base_name(item["name"]): item for item in existing.get(category, [])}
                    merged.update({self._base_name(item["name"]): item for item in items})
                    existing[category] = list(merged.values())

                self._load_fidelity(resolucao, resolution_dir)

        overrides = {
            f"{width}x{height}": sum(len(items) for items in categories.values())
            for (width, height), categories in sorted(self._resolution_templates.items())
        }
        override_count = sum(overrides.values())
        logger.info(
            t("messages.templates_loaded"),
            len(self.templates) + override_count,
            len(self.templates),
            len(self.by_category),
            {
                categoria: len(lista)
                for categoria, lista in sorted(
                    self.by_category.items()
                )
            },
            override_count,
            len(overrides),
            overrides,
        )

        if not self.templates:

            logger.error(
                t("messages.default_templates_missing"),
                DEFAULT_TEMPLATES_DIR,
            )

        self._templates_signature_cache = self._templates_signature()
        self._templates_checked_at = time.monotonic()

    @staticmethod
    def _assina_pastas(pastas):
        """(mtime mais recente, total de .png) — muda com qualquer template
        novo, editado ou removido, sem comparar conteúdo arquivo por arquivo."""

        ultima = 0.0
        total = 0

        for pasta in pastas:

            if not pasta.exists():
                continue

            for arquivo in pasta.rglob("*.png"):

                try:
                    mtime = arquivo.stat().st_mtime

                except OSError:
                    continue

                ultima = max(ultima, mtime)
                total += 1

        return (round(ultima, 3), total)

    def _pastas_resolucao(self):
        """Pastas "LARGURAxALTURA" irmãs da default — os overrides por device."""

        pastas = []

        if not TEMPLATES_DIR.exists():
            return pastas

        roots = [TEMPLATES_DIR]
        if config.DEVICE_TEMPLATE_DIR and TEMPLATES_DIR != SHARED_TEMPLATES_DIR:
            roots.append(SHARED_TEMPLATES_DIR)
        folders = [folder for root in roots if root.is_dir() for folder in root.iterdir()]
        for pasta in sorted(folders):

            if not pasta.is_dir():
                continue

            if pasta in (
                DEFAULT_TEMPLATES_DIR,
                FALLBACK_SELECTOR_DIR,
            ):
                continue

            if self._parse_resolution_dir_name(pasta.name) is None:
                continue

            pastas.append(pasta)

        return pastas

    def _templates_signature(self):
        """Assinatura em duas metades: (defaults, overrides). Separadas porque
        só a primeira obriga a reescalar tudo — e é a segunda que a própria
        thread de aprendizado muda toda vez que grava um template."""

        return (
            self._assina_pastas([DEFAULT_TEMPLATES_DIR]),
            self._assina_pastas(self._pastas_resolucao()),
        )

    def _reassina_overrides(self):
        """Põe a metade de overrides da assinatura em dia com o disco. Chamada
        pela thread de aprendizado depois de gravar: sem isto o watcher lê a
        própria escrita como mudança externa e recarrega os templates a cada
        item aprendido.

        Recalcula do disco em vez de somar 1 ao total — o cv2.imwrite fica
        fora do lock, então a thread de visão pode já ter absorvido esse
        arquivo, e um incremento às cegas deixaria a contagem permanentemente
        adiantada (nunca mais haveria reload). O rglob sai na thread de
        aprendizado, não na de visão."""

        assinatura = self._assina_pastas(self._pastas_resolucao())
        with self._learn_lock:
            if self._templates_signature_cache is None:
                return
            defaults, _ = self._templates_signature_cache
            self._templates_signature_cache = (defaults, assinatura)

    def _maybe_reload_templates(self):
        """Recarrega do disco quando a pasta de templates muda — permite
        adicionar/editar templates (ex.: tools/template_selector.py) sem
        reiniciar o bot."""

        if not TEMPLATES_WATCH_INTERVAL:
            return

        agora = time.monotonic()

        if (
            agora - self._templates_checked_at
            < TEMPLATES_WATCH_INTERVAL
        ):
            return

        self._templates_checked_at = agora

        # Comparar e recarregar sob o MESMO lock: entre calcular a assinatura
        # e agir sobre ela, a thread de aprendizado pode gravar e absorver a
        # própria escrita, e o reload seguinte desfaria esse registro.
        # _load_templates_locked (não load_templates) porque o lock não é
        # reentrante.
        with self._learn_lock:

            if self._learn_writing:
                return

            assinatura = self._templates_signature()

            if assinatura == self._templates_signature_cache:
                return

            manter_defaults = (
                self._templates_signature_cache is not None
                and assinatura[0]
                == self._templates_signature_cache[0]
            )

            logger.info(
                t("messages.templates_reloading"),
                "overrides"
                if manter_defaults
                else "defaults",
            )

            self._load_templates_locked(
                manter_defaults=manter_defaults,
            )

    def _load_category_dirs(self, base_dir, origin):
        """[template] de todas as subpastas de categoria dentro de base_dir."""

        templates = []

        if not base_dir.exists():
            return templates

        for category_dir in sorted(base_dir.iterdir()):

            if not category_dir.is_dir():
                continue

            category = category_dir.name

            for image_path in sorted(
                category_dir.glob("*.png")
            ):

                template = self._load_template(
                    category,
                    image_path,
                    origin,
                )

                if template is not None:
                    templates.append(template)

        return templates

    @staticmethod
    def _parse_resolution_dir_name(name):
        """"LARGURAxALTURA" -> (largura, altura), ou None se o nome não seguir o padrão."""

        largura, _, altura = name.partition("x")

        if not largura.isdigit() or not altura.isdigit():
            return None

        resolucao = int(largura), int(altura)

        return resolucao if all(resolucao) else None

    # "1080x2400_item_001.png" -> ("1080x2400", "item_001.png"). O default
    # acumula recortes de devices diferentes, então o nome carrega a
    # resolução de origem; o miolo é a identidade que liga default e override.
    _SOURCE_PREFIX = re.compile(r"^(\d+x\d+)_(.+)$")

    @classmethod
    def _split_source(cls, name):

        casou = cls._SOURCE_PREFIX.match(name)

        if casou is None:
            return None, name

        return casou.group(1), casou.group(2)

    @classmethod
    def _base_name(cls, name):
        """Nome sem o prefixo de resolução — mesma identidade em qualquer pasta."""

        return cls._split_source(name)[1]

    def template_count(self, frame_width=None, frame_height=None):
        with self._learn_lock:
            if frame_width is not None and frame_height is not None:
                categories = self._resolution_templates.get((frame_width, frame_height), {})
                return sum(len(items) for items in categories.values())
            return sum(
                len(items)
                for categories in self._resolution_templates.values()
                for items in categories.values()
            )

    def _threshold_for(self, category, name):
        return self.item_thresholds.get(
            template_key(category, name), self.category_thresholds.get(category, self.threshold),
        )

    def template_coverage(self, frame_width=None, frame_height=None):
        """(quantos defaults já têm override nesta resolução, total de defaults).
        É o número que diz se a pasta da resolução está completa."""

        if frame_width is None or frame_height is None:

            if self._last_frame_size is None:
                return None

            frame_width, frame_height = self._last_frame_size

        with self._learn_lock:

            # Par (categoria, nome-base): categorias diferentes reusam o
            # mesmo item_NNN.png, então só o nome colapsaria box/item_001
            # com upgrade/item_001 e o total sairia menor que a verdade.
            defaults = {
                (
                    template["category"],
                    self._base_name(template["name"]),
                )
                for template in self.templates
            }

            extras = self._resolution_templates.get(
                (frame_width, frame_height),
                {},
            )

            overrides = {
                (
                    template["category"],
                    self._base_name(template["name"]),
                )
                for lista in extras.values()
                for template in lista
            }

        return len(defaults & overrides), len(defaults)

    @staticmethod
    def _fidelity_path(resolution_dir):
        return resolution_dir / "_fidelity.json"

    def _load_fidelity(self, chave, resolution_dir):
        """Carrega a fidelidade do último recorte salvo nesta resolução."""

        caminho = self._fidelity_path(resolution_dir)

        if not caminho.exists():
            return

        try:

            dados = json.loads(caminho.read_text(encoding="utf-8"))

        except (OSError, ValueError) as error:

            logger.warning(
                t("messages.file_read_failed"),
                caminho,
                error,
            )

            return

        for chave_item, confianca in dados.items():

            categoria, _, nome = chave_item.partition("/")

            if not categoria or not nome:
                continue

            # Nome-base na chave: é a identidade que liga default e
            # override, e é o formato que os _fidelity.json já têm em disco.
            identity = (chave, categoria, self._base_name(nome))
            self._fidelity[identity] = float(confianca)
            self._persisted_fidelity[identity] = float(confianca)

    def _save_fidelity(self, chave):
        """Persiste a fidelidade atual para diagnóstico."""

        resolution_dir = TEMPLATES_DIR / f"{chave[0]}x{chave[1]}"

        with self._learn_lock:
            dados = {
                f"{categoria}/{nome}": confianca
                for (res, categoria, nome), confianca in self._persisted_fidelity.items()
                if res == chave
            }

        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=resolution_dir, delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump(dados, output, ensure_ascii=False, indent=2)
            os.replace(temporary, self._fidelity_path(resolution_dir))
            return True
        except OSError as error:

            logger.warning(
                t("messages.file_save_failed"),
                self._fidelity_path(resolution_dir),
                error,
            )
            return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _load_template(self, category, image_path, origin):

        raw = cv2.imread(
            str(image_path),
            cv2.IMREAD_UNCHANGED,
        )

        if raw is None:

            logger.error(
                t("messages.file_load_failed"),
                image_path,
            )

            return None

        mask = None

        if raw.ndim == 3 and raw.shape[2] == 4:

            alpha = raw[:, :, 3]

            image = raw[:, :, :3]

            # Só vale a pena se houver transparência real.
            if (alpha < 255).any():

                mask = (alpha > 0).astype(np.uint8) * 255

        elif raw.ndim == 2:

            image = cv2.cvtColor(raw, cv2.COLOR_GRAY2BGR)

        else:

            image = raw

        return self._build_template(
            category,
            image_path.name,
            image,
            mask,
            origin,
        )

    def _build_template(self, category, name, image, mask, origin):
        """Separado do carregamento: mesmo caminho para o PNG original e para a versão reescalada, para as duas não divergirem."""

        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

        # HSV calculado uma vez aqui — não a cada candidato em
        # _color_similarity (imagem nunca muda).
        template_hsv = cv2.cvtColor(
            image,
            cv2.COLOR_BGR2HSV,
        ).astype(np.int16)

        height, width = gray.shape[:2]

        # Escala própria deste template (não a global, travada pelo menor de todos).
        scale = self._coarse_scale_for(min(height, width))

        coarse_gray = None
        coarse_mask = None

        if (
            scale < 1.0
            and min(height, width) * scale >= MIN_COARSE_SIDE
        ):

            coarse_gray = cv2.resize(
                gray,
                None,
                fx=scale,
                fy=scale,
                interpolation=cv2.INTER_AREA,
            )

            if mask is not None:

                coarse_mask = cv2.resize(
                    mask,
                    (
                        coarse_gray.shape[1],
                        coarse_gray.shape[0],
                    ),
                    interpolation=cv2.INTER_NEAREST,
                )

        return {
            "category": category,
            "name": name,
            "origin": origin,

            # Resolução em que este recorte foi capturado, quando o nome
            # diz — é o que o overlay mostra como "layout".
            "source": self._split_source(name)[0],

            "image": image,
            "gray": gray,
            "hsv": template_hsv,
            "mask": mask,

            # Bool pré-calculado: `mask > 0` por candidato é
            # uma passada a mais numa máscara constante.
            "mask_valid": None if mask is None else mask > 0,

            "coarse_gray": coarse_gray,
            "coarse_mask": coarse_mask,
            "coarse_scale": scale,

            "width": width,
            "height": height,
        }

    @staticmethod
    def _reference_size(frame_width, frame_height):
        """Referência na orientação do frame: o jogo roda deitado (2400x1080) mas a referência está escrita 1080x2400 — sem a troca a razão sai absurda e nada detecta."""

        ref_width = REFERENCE_WIDTH
        ref_height = REFERENCE_HEIGHT

        if (frame_width > frame_height) != (
            ref_width > ref_height
        ):
            ref_width, ref_height = ref_height, ref_width

        return ref_width, ref_height

    @classmethod
    def _frame_scale(cls, frame_width, frame_height):
        """Fator de escala do template para este frame, via TEMPLATE_SCALE_BASIS — não existe critério universal porque o que varia entre aparelhos é proporção, não só resolução."""

        if not REFERENCE_WIDTH or not REFERENCE_HEIGHT:
            return 1.0

        if not frame_width or not frame_height:
            return 1.0

        ref_width, ref_height = cls._reference_size(
            frame_width,
            frame_height,
        )

        por_largura = frame_width / ref_width
        por_altura = frame_height / ref_height

        if TEMPLATE_SCALE_BASIS == "width":
            return por_largura

        if TEMPLATE_SCALE_BASIS == "height":
            return por_altura

        if TEMPLATE_SCALE_BASIS == "min":
            return min(por_largura, por_altura)

        if TEMPLATE_SCALE_BASIS == "long_side":

            return (
                max(frame_width, frame_height)
                / max(ref_width, ref_height)
            )

        if TEMPLATE_SCALE_BASIS != "short_side":

            logger.warning(
                t("messages.unknown_scale_basis"),
                TEMPLATE_SCALE_BASIS,
            )

        # UI de jogo mobile se ancora na dimensão ESTREITA: o
        # excedente da outra vira mais cenário, não interface
        # maior.
        return (
            min(frame_width, frame_height)
            / min(ref_width, ref_height)
        )

    @classmethod
    def _is_reference(cls, frame_width, frame_height):
        """Frame já na resolução de referência (em qualquer orientação) — caso de custo zero, nada a reescalar."""

        return (frame_width, frame_height) in (
            (REFERENCE_WIDTH, REFERENCE_HEIGHT),
            (REFERENCE_HEIGHT, REFERENCE_WIDTH),
        )

    def _rescale_template(self, template, scale):
        """Mesmo template na escala do frame, ou None se encolher demais."""

        # Escala 1.0: devolve o original — resize daria a mesma dimensão
        # de volta, perdendo nitidez à toa.
        if abs(scale - 1.0) <= 0.005:
            return template

        width = int(round(template["width"] * scale))
        height = int(round(template["height"] * scale))

        if width < 4 or height < 4:
            return None

        interpolation = (
            cv2.INTER_AREA
            if scale < 1.0
            else cv2.INTER_LINEAR
        )

        image = cv2.resize(
            template["image"],
            (width, height),
            interpolation=interpolation,
        )

        mask = None

        if template["mask"] is not None:

            mask = cv2.resize(
                template["mask"],
                (width, height),
                interpolation=cv2.INTER_NEAREST,
            )

        return self._build_template(
            template["category"],
            template["name"],
            image,
            mask,
            template["origin"],
        )

    def _templates_for(self, frame_width, frame_height):
        """Prioriza recortes nativos e usa defaults para identidades ainda não aprendidas."""

        chave = (frame_width, frame_height)

        cacheados = self._scaled_cache.get(chave)

        if cacheados is not None:
            return cacheados

        # Snapshot rápido sob lock: a thread de aprendizado também escreve
        # em _resolution_templates/_scaled_cache.
        with self._learn_lock:

            versao = self._overrides_versao

            extras_brutos = self._resolution_templates.get(chave)

            extras = (
                None
                if extras_brutos is None
                else {
                    categoria: list(lista)
                    for categoria, lista in extras_brutos.items()
                }
            )

        cacheados = {
            categoria: list(lista)
            for categoria, lista in (extras or {}).items()
        }

        if not self.layout_only:
            conhecidos = {
                (categoria, self._base_name(template["name"]))
                for categoria, lista in cacheados.items()
                for template in lista
            }
            faltantes = [
                template for template in self.templates
                if (template["category"], self._base_name(template["name"])) not in conhecidos
            ]
            if faltantes:
                for categoria, lista in self._defaults_for(frame_width, frame_height, faltantes).items():
                    cacheados.setdefault(categoria, []).extend(lista)

        with self._learn_lock:

            # Override commitado enquanto o snapshot era copiado: o pop
            # dele não achou nada para invalidar, e publicar agora deixaria
            # o cache sem o override, sem nada pendente para corrigi-lo.
            if versao == self._overrides_versao:
                self._scaled_cache[chave] = cacheados

        return cacheados

    def _defaults_for(self, frame_width, frame_height, templates=None):
        """Cria e mantém variantes somente dos defaults pedidos nesta resolução."""

        chave = (frame_width, frame_height)
        templates = self.templates if templates is None else templates
        selecao = tuple((template["category"], template["name"]) for template in templates)

        if self._defaults_selection.get(chave) == selecao:
            return self._defaults_cache[chave]

        anteriores = self._default_variants_cache.get(chave, {})
        novos = [
            template for template in templates
            if (template["category"], template["name"]) not in anteriores
        ]
        gerados = self._rescale_defaults(frame_width, frame_height, novos) if novos else {}
        variantes = {}
        for categoria, lista in gerados.items():
            for template in lista:
                variantes.setdefault((categoria, template["name"]), []).append(template)

        cacheados = {}
        for identidade in selecao:
            lista = anteriores.get(identidade, variantes.get(identidade, []))
            if lista:
                cacheados.setdefault(identidade[0], []).extend(lista)

        self._default_variants_cache[chave] = {**anteriores, **variantes}
        self._defaults_selection[chave] = selecao
        self._defaults_cache[chave] = cacheados

        return cacheados

    def _rescale_defaults(self, frame_width, frame_height, templates=None):
        """Templates default reescalados para este frame, em várias escalas ao redor da base (nenhuma aposta única: 8% de erro de escala já derruba a confiança abaixo de 0.95, e a supressão por sobreposição + ordenação por confiança escolhe o melhor entre elas)."""

        base = self._frame_scale(frame_width, frame_height)

        escalas_base = sorted(
            {
                round(base * passo, 4)
                for passo in TEMPLATE_SCALE_STEPS
                if passo > 0
            }
        ) or [round(base, 4)]

        base_arredondada = round(base, 4)

        categorias = {}

        for template in self.templates if templates is None else templates:

            nome_base = self._base_name(template["name"])

            # O seletor salva pixels crus de qualquer device no default;
            # a referência global só vale para os recortes sem procedência.
            origem = self._parse_resolution_dir_name(
                template.get("source") or ""
            )
            escala_origem = (
                self._frame_scale(*origem)
                if origem is not None
                else 1.0
            )
            variantes = []

            for escala in escalas_base:

                escala /= escala_origem

                variante = self._rescale_template(
                    template,
                    escala,
                )

                if variante is None:
                    continue

                # _rescale_template devolve o PRÓPRIO template quando a
                # escala é ~1.0: anotar nele contaminaria self.templates.
                if variante is template:
                    variante = dict(template)

                variante["nome_base"] = nome_base
                variante["nome_escala"] = template["name"]
                variante["escala"] = escala
                variante["escala_base"] = (
                    abs(escala * escala_origem - base_arredondada)
                    < 1e-8
                )

                variantes.append(variante)

            for indice, variante in enumerate(variantes):

                # Só variantes viáveis contam para concluir a calibração;
                # recortes que encolheram demais não serão procurados.
                variante["indice_escala"] = indice
                variante["total_escalas"] = len(variantes)

                categorias.setdefault(
                    variante["category"],
                    [],
                ).append(variante)

        logger.info(
            t("messages.frame_template_scales"),
            frame_width,
            frame_height,
            REFERENCE_WIDTH,
            REFERENCE_HEIGHT,
            sum(len(lista) for lista in categorias.values()),
            len(escalas_base),
            escalas_base,
            base,
            TEMPLATE_SCALE_BASIS,
        )

        return categorias

    def _queue_learn_candidate(
        self,
        frame_color,
        template,
        x,
        y,
        frame_width,
        frame_height,
        confidence,
        sequence=None,
    ):
        """Entrega o melhor recorte pendente por identidade."""

        chave = (frame_width, frame_height)
        categoria = template["category"]

        # Nome-base: o default carrega a resolução em que foi recortado e o
        # override não, então só o miolo identifica os dois como o mesmo
        # template — sem isso o mesmo item viraria duas entradas de
        # fidelidade e o aprendizado regravaria a cada passada.
        nome = self._base_name(template["name"])

        if template.get("origin", "default") != "default":
            return

        if not self._threshold_for(categoria, nome) <= confidence <= 1.000001:
            return
        confidence = min(confidence, 1.0)

        altura = template["height"]
        largura = template["width"]

        crop = frame_color[y:y + altura, x:x + largura]

        if crop.shape[:2] != (altura, largura):
            return

        difference = cv2.absdiff(crop, template["image"]).max(axis=2)
        valid = template["mask_valid"]
        if valid is not None:
            difference = difference[valid]
        if not difference.size:
            return
        pending_fidelity = min(confidence, 1.0 - float(difference.mean()) / 255.0)

        try:

            with self._learn_queue_lock:

                if self._learn_stopping:
                    return

                if sequence is None:
                    self._learn_sequence += 1
                    sequence = self._learn_sequence
                else:
                    self._learn_sequence = max(self._learn_sequence, sequence)

                identity = (chave, categoria, nome)
                pending = self._learn_pending.get(identity)
                if pending is not None and pending_fidelity <= pending[7]:
                    return

                if pending is not None and np.array_equal(crop, pending[3]):
                    crop = pending[3]
                else:
                    crop = crop.copy()

                candidato = (categoria, nome, chave, crop, confidence, sequence, template, pending_fidelity)
                if pending is None:
                    self._learn_queue.put_nowait((_LEARN_CANDIDATE, identity))
                self._learn_pending[identity] = candidato

        except queue.Full:
            pass

    def _reference_for_crop(self, reference, crop):
        height, width = crop.shape[:2]
        if (width, height) == (reference["width"], reference["height"]):
            return reference
        interpolation = cv2.INTER_AREA if width < reference["width"] else cv2.INTER_LINEAR
        image = cv2.resize(reference["image"], (width, height), interpolation=interpolation)
        mask = reference["mask"]
        if mask is not None:
            mask = cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST)
        return self._build_template(reference["category"], reference["name"], image, mask, "default")

    def _crop_fidelity(self, crop, reference):
        if crop.shape != reference["image"].shape:
            return None
        difference = cv2.absdiff(crop, reference["image"]).max(axis=2)
        valid = reference["mask_valid"]
        if valid is not None:
            difference = difference[valid]
        if not difference.size or difference.mean() > 24 or (difference > 48).mean() > 0.10:
            return None
        mask = reference["mask"]
        _, crop_contrast = cv2.meanStdDev(crop, mask=mask)
        _, reference_contrast = cv2.meanStdDev(reference["image"], mask=mask)
        if crop_contrast.mean() < 0.60 * reference_contrast.mean():
            return None
        minimum_color = CATEGORY_COLOR_THRESHOLDS.get(reference["category"], self.color_threshold)
        if self._color_similarity(crop, reference, 0, 0) < minimum_color:
            return None
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        if mask is None:
            score = cv2.matchTemplate(gray, reference["gray"], cv2.TM_CCOEFF_NORMED)[0, 0]
        else:
            score = cv2.matchTemplate(gray, reference["gray"], cv2.TM_CCORR_NORMED, mask=mask)[0, 0]
        if not np.isfinite(score) or score < self._threshold_for(
            reference["category"], self._base_name(reference["name"]),
        ):
            return None
        return min(float(np.clip(score, 0.0, 1.0)), 1.0 - float(difference.mean()) / 255.0)

    def learn_action(self, frame, detection):
        """Aprende somente a detecção que originou uma ação executada."""

        if not self.learn_resolution_templates or frame is None:
            return

        template = detection.get("_template") if detection else None

        if template is None:
            return

        self._queue_learn_candidate(
            frame,
            template,
            detection["x"],
            detection["y"],
            frame.shape[1],
            frame.shape[0],
            detection.get("confidence", 0.0),
            detection.get("_learn_sequence"),
        )

    def _queue_refresh_frame(self, frame, categories=None, *, timestamp=None):
        if not self.learn_resolution_templates:
            return None

        with self._learn_queue_lock:
            if self._learn_stopping:
                return None

            categories = None if categories is None else tuple(categories)
            context = frame.shape[:2]
            if context != self._refresh_context:
                self._refresh_context = context
                self._refresh_context_sequence = self._learn_sequence + 1
                self._discovery_missing = True
                self._refresh_started_at = None
                self._refresh_preview = None
            self._learn_sequence += 1
            sequence = self._learn_sequence

            now = time.monotonic()
            interval = (
                TEMPLATE_DISCOVERY_INTERVAL
                if self._discovery_missing else TEMPLATE_REFRESH_INTERVAL
            )
            if (
                not self._refresh_pending
                and self._refresh_started_at is not None
                and now - self._refresh_started_at < interval
            ):
                return sequence

            self._refresh_frame = (
                frame.copy(), sequence, categories, now if timestamp is None else timestamp,
            )
            if not self._refresh_pending:
                self._refresh_pending = True
                self._learn_queue.put_nowait(_REFRESH_FRAME)

            return sequence

    def queue_template_discovery(self, frame, categories=None, *, timestamp=None):
        """Agenda uma busca independente com o frame mais recente."""
        return self._queue_refresh_frame(frame, categories, timestamp=timestamp)

    def _refresh_defaults(self, frame, sequence, categories=None, timestamp=None):
        with self._learn_queue_lock:
            if sequence < self._refresh_context_sequence:
                return
        if self._refresh_scanner is None:
            from vision.template_updater import DefaultTemplateScanner

            self._refresh_scanner = DefaultTemplateScanner(self)

        started = time.monotonic()
        detections, searched_categories = self._refresh_scanner.detect_discovery(frame, categories)
        self.discovery_duration.add(time.monotonic() - started)
        with self._learn_queue_lock:
            if sequence < self._refresh_context_sequence:
                return
            self._discovery_missing = self._refresh_scanner.discovery_missing
            self.discovery_progress = getattr(self._refresh_scanner, "discovery_progress", (0, 0))
            self._refresh_preview = (
                frame,
                tuple(detection.copy() for detection in detections),
                searched_categories,
                time.monotonic() if timestamp is None else timestamp,
            )
        height, width = frame.shape[:2]
        for detection in sorted(detections, key=lambda item: item["confidence"], reverse=True):
            template = detection["_template"]
            self._queue_learn_candidate(
                frame, template,
                detection["x"], detection["y"], width, height,
                detection["confidence"], sequence,
            )

    def template_discovery_preview(self):
        """Última análise do atualizador de templates, sem disparar nova busca."""

        with self._learn_queue_lock:
            if self._refresh_preview is None:
                return None
            frame, detections, categories, timestamp = self._refresh_preview
            return frame, tuple(detection.copy() for detection in detections), categories, timestamp

    def _learn_worker(self):
        """Gera e atualiza templates por resolução fora da visão principal."""

        while True:

            try:
                item = self._learn_queue.get(timeout=1.0)
            except queue.Empty:
                try:
                    self._flush_dirty_templates(due_only=True)
                except Exception:
                    logger.exception(t("messages.learning_candidate_error"))
                continue

            try:

                if item is None:
                    return

                if item is _REFRESH_FRAME:
                    with self._learn_queue_lock:
                        pending = self._refresh_frame
                        self._refresh_frame = None
                        self._refresh_pending = False
                        self._refresh_started_at = time.monotonic()
                    if pending is not None:
                        self._refresh_defaults(*pending)
                elif item[0] is _LEARN_CANDIDATE:
                    with self._learn_queue_lock:
                        pending = self._learn_pending.pop(item[1], None)
                    if pending is not None:
                        self._process_learn_candidate(*pending)
                else:
                    self._process_learn_candidate(*item)

            except Exception:

                logger.exception(
                    t("messages.learning_candidate_error")
                )

            finally:
                self._learn_queue.task_done()

            try:
                self._flush_dirty_templates(due_only=True)
            except Exception:
                logger.exception(t("messages.learning_candidate_error"))

    def _process_learn_candidate(
        self,
        categoria,
        nome,
        chave,
        crop,
        confidence,
        sequence=None,
        reference=None,
        pending_fidelity=None,
    ):

        fidelity_id = (chave, categoria, nome)

        if not self._threshold_for(categoria, nome) <= confidence <= 1.0:
            return

        with self._learn_lock:
            anterior = next((
                template for template in self._resolution_templates.get(chave, {}).get(categoria, [])
                if self._base_name(template["name"]) == nome
            ), None)
            self._learn_writing = True

        try:
            mask = None
            if reference is not None:
                confidence = self._crop_fidelity(crop, reference)
                if confidence is None:
                    return
                mask = reference["mask"]
                if anterior is not None:
                    old_reference = self._reference_for_crop(reference, anterior["image"])
                    old_score = self._crop_fidelity(anterior["image"], old_reference)
                    if old_score is not None and confidence <= old_score + 1e-6:
                        return
            elif anterior is not None and confidence <= self._fidelity.get(fidelity_id, -1):
                return

            self._write_learn_candidate(categoria, nome, chave, crop, confidence, sequence, mask)
        finally:
            with self._learn_lock:
                self._learn_writing = False

    def _write_learn_candidate(
        self, categoria, nome, chave, crop, confidence, sequence, mask=None, force=False,
    ):
        fidelity_id = (chave, categoria, nome)
        frame_width, frame_height = chave
        novo = self._build_template(
            categoria,
            nome,
            crop,
            mask,
            "override",
        )
        now = time.monotonic()

        # A detecção passa a usar o recorte novo imediatamente. Persistir é
        # apenas um checkpoint: não deve ficar escrevendo o SSD a cada frame.
        with self._learn_lock:
            anterior = self._fidelity.get(fidelity_id)
            self._fidelity[fidelity_id] = confidence
            if sequence is not None:
                self._learned_sequence[fidelity_id] = sequence

            lista = self._resolution_templates.setdefault(
                chave, {}
            ).setdefault(categoria, [])
            lista[:] = [
                template for template in lista
                if self._base_name(template["name"]) != nome
            ]
            lista.append(novo)
            self._scaled_cache.pop(chave, None)
            self._ordem_cache.clear()
            self._overrides_versao += 1
            self._dirty_templates[fidelity_id] = (
                categoria, nome, chave, crop, confidence, sequence, mask,
            )
            persist = force or (
                now - self._last_template_persist.get(
                    fidelity_id,
                    float("-inf"),
                ) >= max(0.0, TEMPLATE_PERSIST_INTERVAL)
            )

        if not persist:
            return

        destino_dir = (
            TEMPLATES_DIR
            / f"{frame_width}x{frame_height}"
            / categoria
        )

        destino_dir.mkdir(parents=True, exist_ok=True)

        destino = destino_dir / nome

        image = crop if mask is None else np.dstack((crop, mask))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", dir=destino_dir, delete=False) as output:
                temporary = Path(output.name)
            if not cv2.imwrite(str(temporary), image):
                raise OSError("template encoding failed")
            os.replace(temporary, destino)
        except OSError:

            logger.warning(
                t("messages.learned_template_save_failed"),
                destino,
            )

            return
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

        with self._learn_lock:
            self._persisted_fidelity[fidelity_id] = confidence
        saved_metadata = self._save_fidelity(chave)
        self._reassina_overrides()

        with self._learn_lock:
            self._last_template_persist[fidelity_id] = now
            if saved_metadata is not False:
                self._dirty_templates.pop(fidelity_id, None)

        logger.info(
            t("messages.override_threshold"),
            frame_width,
            frame_height,
            categoria,
            nome,
            "-" if anterior is None else f"{anterior:.4f}",
            confidence,
        )

    def _flush_dirty_templates(self, due_only=False):
        with self._learn_lock:
            now = time.monotonic()
            pending = [
                candidate for identity, candidate in self._dirty_templates.items()
                if not due_only or now - self._last_template_persist.get(identity, float("-inf"))
                >= max(0.0, TEMPLATE_PERSIST_INTERVAL)
            ]
            self._learn_writing = bool(pending)
        try:
            for candidate in pending:
                self._write_learn_candidate(*candidate, force=True)
        finally:
            if pending:
                with self._learn_lock:
                    self._learn_writing = False

    def _color_similarity(
        self,
        frame,
        template,
        x,
        y,
    ):
        """Compara em HSV: matiz é circular (distância 179<->0 é 1), pesado por saturação (dessaturado = matiz é ruído); brilho pesa pouco (varia com animação/iluminação)."""

        template_height = template["height"]
        template_width = template["width"]

        roi = frame[
            y:y + template_height,
            x:x + template_width
        ]

        if roi.shape[:2] != (template_height, template_width):
            return 0.0

        # Só a ROI é convertida: o HSV do template já veio
        # pronto de _build_template.
        roi_hsv = cv2.cvtColor(
            roi,
            cv2.COLOR_BGR2HSV,
        ).astype(np.int16)

        template_hsv = template["hsv"]

        # OpenCV usa H em 0..179 — volta completa é 180, distância máxima real é 90.
        hue_difference = np.abs(
            roi_hsv[:, :, 0] - template_hsv[:, :, 0]
        )

        hue_difference = np.minimum(
            hue_difference,
            180 - hue_difference,
        )

        hue_difference = hue_difference / 90.0

        saturation_difference = np.abs(
            roi_hsv[:, :, 1] - template_hsv[:, :, 1]
        ) / 255.0

        value_difference = np.abs(
            roi_hsv[:, :, 2] - template_hsv[:, :, 2]
        ) / 255.0

        # Num pixel cinza o matiz não significa nada — por isso o peso por saturação.
        saturation_weight = np.minimum(
            roi_hsv[:, :, 1],
            template_hsv[:, :, 1],
        ) / 255.0

        difference = (
            0.60 * hue_difference * saturation_weight
            + 0.30 * saturation_difference
            + 0.10 * value_difference
        )

        valid = template["mask_valid"]

        if valid is not None:

            if not valid.any():
                return 0.0

            mean_difference = float(
                difference[valid].mean()
            )

        else:

            mean_difference = float(difference.mean())

        return max(0.0, 1.0 - mean_difference)

    def _resolve_roi(
        self,
        category,
        frame_width,
        frame_height,
    ):
        """Converte a ROI fracionária da categoria em pixels: (x1, y1, x2, y2)."""

        chave = (category, frame_width, frame_height)

        cacheada = self._roi_cache.get(chave)

        if cacheada is not None:
            return cacheada

        resolvida = self._compute_roi(
            category,
            frame_width,
            frame_height,
        )

        self._roi_cache[chave] = resolvida

        return resolvida

    def _compute_roi(
        self,
        category,
        frame_width,
        frame_height,
    ):

        roi = self.category_rois.get(category)

        if not roi:

            return (0, 0, frame_width, frame_height)

        x1 = max(0, int(roi[0] * frame_width))
        y1 = max(0, int(roi[1] * frame_height))

        x2 = min(frame_width, int(roi[2] * frame_width))
        y2 = min(frame_height, int(roi[3] * frame_height))

        if x2 <= x1 or y2 <= y1:

            logger.warning(
                t("messages.invalid_roi"),
                category,
                roi,
            )

            return (0, 0, frame_width, frame_height)

        return (x1, y1, x2, y2)

    def _na_escala_da_vez(self, template, escalas_ativas, agora):
        """Esta variante entra na passada?

        Override entra sempre (nasceu na resolução do device, não tem pente).
        Escala já promovida: só a variante dela. Durante a calibração,
        mantém a melhor e examina as variantes ainda não vistas."""

        nome_base = template.get("nome_escala", template.get("nome_base"))

        if nome_base is None or not ESCALA_UNICA_POR_TEMPLATE:
            return True

        entrada = escalas_ativas.get(nome_base)

        if entrada is None:
            return True

        escala, _, quando, vistos = entrada

        if agora - quando > ESCALA_ATIVA_TTL:

            # Parou de bater há tempo demais para ainda ser a escala
            # certa (zoom mudou): volta a sondar em vez de ficar cego.
            del escalas_ativas[nome_base]
            return True

        total = template.get("total_escalas") or 1
        completo = (1 << total) - 1

        indice = template.get("indice_escala", 0)

        if vistos == completo:
            # Promovida: só a escala vencedora
            return template["escala"] == escala

        return template["escala"] == escala or not (vistos >> indice & 1)

    @staticmethod
    def _anota_escala(
        escalas_ativas,
        template,
        confidence,
        agora,
    ):
        """Registra a escala examinada; confiança None significa que não
        bateu. Promove a melhor quando todas as variantes foram vistas."""

        nome_base = template.get("nome_escala", template["nome_base"])
        indice = template.get("indice_escala", 0)

        anterior = escalas_ativas.get(nome_base)

        if anterior is None:

            if confidence is not None:

                escalas_ativas[nome_base] = (
                    template["escala"],
                    confidence,
                    agora,
                    1 << indice,
                )

            return

        escala, melhor, quando, vistos = anterior

        vistos |= 1 << indice

        if confidence is not None and confidence > melhor:

            escala = template["escala"]
            melhor = confidence

        if confidence is not None:
            quando = agora

        escalas_ativas[nome_base] = (
            escala,
            melhor,
            quando,
            vistos,
        )

    def _em_sonda(self, categoria):
        """Categoria sem nenhuma escala promovida — o pico visto no
        diagnóstico é de uma escala das cinco, não o melhor possível."""

        if self._last_frame_size is None:
            return False

        ativas = self._escala_ativa.get(
            (self._last_frame_size, categoria),
            {},
        )

        if not ativas:
            return True

        templates = self._scaled_cache.get(self._last_frame_size, {}).get(
            categoria, []
        )

        for template in templates:

            nome = template.get("nome_escala", template.get("nome_base"))
            entrada = ativas.get(nome)
            total = template.get("total_escalas") or 1

            if entrada is not None and entrada[3] == (1 << total) - 1:
                return False

        return True

    def _marca_quente(self, chave_categoria, nome, agora):
        """Quem bateu vai para o início da fila da categoria."""

        quentes = self._quentes.setdefault(chave_categoria, {})

        if nome not in quentes:
            self._quentes_versao += 1

        quentes[nome] = agora

    def reset_prioridades(self):
        self._limpar_prioridades.set()

    def request_full_scan(self):
        self._full_scan_requested.set()

    def _particao_quente(self, chave_categoria, lista, teto, agora):
        """(quentes, frios) da categoria. O prefixo quente é limitado a
        teto-2 nomes: sem essa folga, alguns falsos-positivos estáveis nas
        primeiras posições consumiriam o teto todo frame e a cauda nunca
        seria procurada."""

        cacheada = self._ordem_cache.get(chave_categoria)

        # cacheada[1] is lista: um reload/override troca a lista da
        # categoria, e a thread de visão regravaria a partição antiga por
        # cima do clear da thread de aprendizado.
        if (
            cacheada is not None
            and cacheada[0] == self._quentes_versao
            and cacheada[1] is lista
            and agora <= cacheada[5]
        ):
            return cacheada[3], cacheada[4]

        quentes = self._quentes.get(chave_categoria) or {}

        recentes = sorted(
            (
                nome
                for nome, quando in quentes.items()
                if agora - quando <= QUENTES_TTL
            ),
            key=lambda nome: quentes[nome],
            reverse=True,
        )[: max(1, teto - 2)]

        frescos = set(recentes)

        na_frente = []
        frios = []

        for template in lista:

            nome = (
                template.get("nome_base")
                or template["name"]
            )

            if nome in frescos:
                na_frente.append(template)

            else:
                frios.append(template)

        self._ordem_cache[chave_categoria] = (
            self._quentes_versao,
            lista,
            agora,
            na_frente,
            frios,
            min((quentes[nome] + QUENTES_TTL for nome in recentes), default=agora + QUENTES_TTL),
        )

        return na_frente, frios

    def _fila_categoria(self, chave_categoria, lista, sonda, agora):
        """Fila da categoria: quem bateu há pouco na frente, e a cauda fria
        girada a cada passada. Sem o giro, o corte por cota deixaria o fim da
        cauda sem nunca ser procurado."""

        teto = CATEGORY_MATCH_BUDGET.get(chave_categoria[1], 0)

        if not teto:
            return lista

        na_frente, frios = self._particao_quente(
            chave_categoria,
            lista,
            teto,
            agora,
        )

        if not frios:
            return na_frente

        giro = (sonda * teto) % len(frios)

        return (
            na_frente
            + frios[giro:]
            + frios[:giro]
        )

    def detect(self, frame, categories=None, exhaustive=False):
        """Detecções aprovadas, ordenadas por confiança (maior primeiro). `categories` filtra a busca (permite a StateMachine procurar 2 templates em vez de 43)."""

        if not exhaustive and self._full_scan_requested.is_set():
            self._full_scan_requested.clear()
            exhaustive = True

        if self._limpar_prioridades.is_set():
            self._limpar_prioridades.clear()
            self._quentes.clear()
            self._ordem_cache.clear()

        self._maybe_reload_templates()

        if frame is None:
            return []

        if DETECTOR_DEBUG_MISSES:

            self._best = {}
            self._best_color = {}

        if frame.ndim == 3:

            frame_gray = cv2.cvtColor(
                frame,
                cv2.COLOR_BGR2GRAY,
            )

            frame_color = frame

        else:

            frame_gray = frame

            frame_color = cv2.cvtColor(
                frame,
                cv2.COLOR_GRAY2BGR,
            )

        frame_height, frame_width = frame_gray.shape[:2]
        learn_sequence = None

        chave = (frame_width, frame_height)

        self._last_frame_size = chave

        # Frames reduzidos sob demanda (cada template tem sua escala): no
        # estado UPGRADE, com 4 templates, sai 1 resize e não 7.
        coarse_frames = {}

        def coarse_for(scale):

            if scale >= 1.0:
                return None

            if scale not in coarse_frames:

                coarse_frames[scale] = cv2.resize(
                    frame_gray,
                    None,
                    fx=scale,
                    fy=scale,
                    interpolation=cv2.INTER_AREA,
                )

            return coarse_frames[scale]

        # Templates deste frame por categoria (índice original se já na referência).
        por_categoria = self._templates_for(
            frame_width,
            frame_height,
        )

        # `categories` vem na ordem das regras do estado; a StateMachine age
        # na primeira que casar, então parar aqui poupa trabalho que nunca
        # viraria ação (medido: 264ms -> ~20ms quando uma regra de cima casa).
        # Parada é por categoria, nunca dentro dela (evita perder detecções
        # repetidas da mesma categoria). Sem filtro, nada é interrompido —
        # caminho do overlay de diagnóstico e do dataset, que querem a tela inteira.
        if categories is not None:

            ordem = []
            vistas = set()

            for category in categories:

                if category in vistas:
                    continue

                vistas.add(category)

                if category in por_categoria:
                    ordem.append(category)

            parar_na_prioridade = VISION_PRIORITY_STOP and not exhaustive

        else:

            ordem = list(por_categoria)

            parar_na_prioridade = False

        # Sem filtro de categoria, quem chamou quer a tela inteira
        # (cobertura do main_layouts, overlay de diagnóstico): nem teto de
        # detecções nem sonda de escala — as duas existem para poupar
        # trabalho que não viraria ação, e aqui não há ação nenhuma.
        exaustiva = categories is None or exhaustive

        # Quantos templates a passada de fato olhou: é o
        # número que explica um HUD vazio ("procurou 0").
        self.last_searched = 0
        self.last_total = 0

        self._parciais = set()

        agora = time.monotonic()

        detections = []

        procuradas = []

        for category in ordem:

            procuradas.append(category)

            min_threshold = self.category_thresholds.get(
                category,
                self.threshold,
            )
            min_color_threshold = CATEGORY_COLOR_THRESHOLDS.get(
                category,
                self.color_threshold,
            )

            roi = self._resolve_roi(
                category,
                frame_width,
                frame_height,
            )

            # Onde o _match anota o melhor match desta
            # categoria, para o diagnóstico.
            self._debug_category = category

            chave_categoria = (chave, category)

            escalas_ativas = self._escala_ativa.setdefault(
                chave_categoria,
                {},
            )

            sonda = self._sonda.get(chave_categoria, 0)

            # A StateMachine age em UMA detecção por frame: varrer os 86
            # templates de food depois de já ter o teto de pratos na mão não
            # muda decisão nenhuma. Corta só DEPOIS de achar, então passada
            # parcial nunca é confundida com tela vazia (que dispararia o
            # swipe de exploração). 0 = categoria varrida inteira.
            teto = (
                0
                if exaustiva
                else CATEGORY_MATCH_BUDGET.get(category, 0)
            )

            cota = (
                0
                if exaustiva
                else CATEGORY_SCAN_QUOTA.get(category, 0)
            )

            fila = (
                por_categoria[category]
                if exaustiva
                else self._fila_categoria(
                    chave_categoria,
                    por_categoria[category],
                    sonda,
                    agora,
                )
            )

            escalas_preferidas = {}
            escalas_confirmadas = set()
            if self._prefer_active_scale and ESCALA_UNICA_POR_TEMPLATE:
                # A descoberta recalibra com os acertos desta passada se a escala anterior falhar.
                nomes = {template["nome_escala"] for template in fila}
                for nome in nomes:
                    ativa = escalas_ativas.pop(nome, None)
                    if ativa is not None and agora - ativa[2] <= ESCALA_ATIVA_TTL:
                        escalas_preferidas[nome] = ativa[0]
                if escalas_preferidas:
                    fila = sorted(
                        fila,
                        key=lambda template: template["escala"]
                        != escalas_preferidas.get(template["nome_escala"]),
                    )

            self.last_total += len(fila)

            # Itens distintos, não candidatos: MAX_MATCHES_PER_TEMPLATE
            # permite 12 candidatos de um único template, e o teto existe
            # para a StateMachine ter alternativas de verdade quando
            # descarta uma detecção (_is_ignored_food).
            achados = set()

            olhados = 0

            for template in fila:
                nome_escala = template.get("nome_escala")
                if nome_escala in escalas_confirmadas:
                    continue

                if (
                    template["width"] > frame_width
                    or template["height"] > frame_height
                ):
                    continue

                if not exaustiva and not self._na_escala_da_vez(
                    template,
                    escalas_ativas,
                    agora,
                ):
                    continue

                self.last_searched += 1

                olhados += 1

                min_threshold = self._threshold_for(
                    category, template.get("nome_base") or template["name"],
                )
                coarse_frame = (
                    coarse_for(template["coarse_scale"])
                    if template["coarse_gray"] is not None else None
                )
                candidates = self._search(
                    frame_gray,
                    coarse_frame,
                    template,
                    min_threshold,
                    roi,
                )

                for x, y, confidence in candidates:

                    color_similarity = self._color_similarity(
                        frame_color,
                        template,
                        x,
                        y,
                    )

                    if DETECTOR_DEBUG_MISSES:

                        self._best_color[category] = max(
                            self._best_color.get(
                                category,
                                0.0,
                            ),
                            color_similarity,
                        )

                    if color_similarity < min_color_threshold:
                        continue

                    if (
                        nome_escala in escalas_preferidas
                        and template["escala"] == escalas_preferidas[nome_escala]
                    ):
                        escalas_confirmadas.add(nome_escala)

                    nome_base = template.get("nome_base")

                    achados.add(
                        nome_base or template["name"]
                    )

                    if nome_base is not None:

                        self._anota_escala(
                            escalas_ativas,
                            template,
                            confidence,
                            agora,
                        )

                    self._marca_quente(
                        chave_categoria,
                        nome_base or template["name"],
                        agora,
                    )

                    # Caminho do template: /origin/category/name
                    origin = template.get("origin", "default")
                    template_path = f"/{origin}/{category}/{template['name']}"

                    detections.append(
                        {
                            "category": category,
                            "name": template["name"],
                            "template_path": template_path,
                            "origin": template["origin"],
                            "source": template["source"],
                            "_template": template,
                            "_learn_sequence": learn_sequence,

                            "confidence": float(confidence),
                            "color_similarity": float(
                                color_similarity
                            ),
                            "min_threshold": float(
                                min_threshold
                            ),
                            "template_scale": float(
                                template.get("escala", 1.0)
                            ),

                            "x": int(x),
                            "y": int(y),

                            "width": template["width"],
                            "height": template["height"],
                        }
                    )

                if template.get("nome_base") is not None:

                    self._anota_escala(
                        escalas_ativas,
                        template,
                        None,
                        agora,
                    )

                # Os dois cortes só valem DEPOIS de achar: passada parcial
                # com detecção não pode ser confundida com tela vazia, que em
                # NORMAL dispara o swipe de exploração. Nada encontrado =
                # categoria varrida inteira.
                if achados and (
                    (teto and len(achados) >= teto)
                    or (cota and olhados >= cota)
                ):

                    self._parciais.add(category)

                    break

            achou = len(achados)

            if achou:

                self._secas.pop(chave_categoria, None)

            elif category not in self._parciais:

                secas = self._secas.get(chave_categoria, 0) + 1

                # Categoria sumiu por várias passadas seguidas: pode ser o
                # zoom da câmera do jogo, que muda a escala de tudo. Remove
                # as escalas antigas para recalibrar na próxima passada.
                if secas >= ESCALA_LIBERA_SECAS:

                    escalas_ativas.clear()

                    secas = 0

                self._secas[chave_categoria] = secas

            self._sonda[chave_categoria] = sonda + 1

            if achou and parar_na_prioridade:
                break

        # Vários templates da mesma categoria acertam o mesmo ícone — sem
        # supressão, uma comida vira 5 detecções.
        if DETECTOR_DEBUG_MISSES:

            # Só as categorias que a passada realmente olhou — com parada por
            # prioridade, listar as de baixo como "não detectado" seria falso.
            self._report_misses(
                set(procuradas) - self._parciais,
                detections,
            )

        detections = self._suppress(detections)

        incomplete = bool(self._parciais) or len(procuradas) < len(ordem)
        for detection in detections:
            detection["_search_incomplete"] = incomplete

        # Maior confiança primeiro: a StateMachine passa a
        # agir sobre o MELHOR match, não sobre o primeiro
        # em ordem alfabética de arquivo.
        detections.sort(
            key=lambda item: item["confidence"],
            reverse=True,
        )

        return detections

    def _search(
        self,
        frame_gray,
        coarse_frame,
        template,
        min_threshold,
        roi,
    ):
        """Devolve [(x, y, confiança)] em resolução cheia."""

        coarse_template = template["coarse_gray"]
        match = partial(
            self._match,
            blocked=template["category"] in config.BLOCK_CATEGORIES,
        )

        # Sem estágio grosso: busca direta.
        if coarse_frame is None or coarse_template is None:

            return match(
                frame_gray,
                template["gray"],
                template["mask"],
                min_threshold,
                roi,
                MAX_MATCHES_PER_TEMPLATE,
            )

        # Estágio 1 (grosso): threshold mais permissivo — a redução degrada
        # a confiança, e descartar aqui é irreversível.
        scale = template["coarse_scale"]

        coarse_roi = (
            int(roi[0] * scale),
            int(roi[1] * scale),
            min(
                coarse_frame.shape[1],
                int(round(roi[2] * scale)),
            ),
            min(
                coarse_frame.shape[0],
                int(round(roi[3] * scale)),
            ),
        )

        coarse_hits = match(
            coarse_frame,
            coarse_template,
            template["coarse_mask"],
            max(0.0, min_threshold - self.coarse_margin),
            coarse_roi,
            MAX_MATCHES_PER_TEMPLATE,
        )

        if not coarse_hits:
            return []

        # Estágio 2 (fino): reconfirma cada candidato em resolução cheia
        # numa janela — a confiança devolvida já é comparável à versão sem estágios.
        results = []

        template_height = template["height"]
        template_width = template["width"]

        # Cada pixel reduzido corresponde a 1 / scale pixels no original.
        refine_slack = max(REFINE_SLACK, math.ceil(1 / scale))
        for coarse_x, coarse_y, _ in coarse_hits:

            estimated_x = int(coarse_x / scale)
            estimated_y = int(coarse_y / scale)

            window = (
                max(roi[0], estimated_x - refine_slack),
                max(roi[1], estimated_y - refine_slack),
                min(
                    roi[2],
                    estimated_x + template_width
                    + refine_slack,
                ),
                min(
                    roi[3],
                    estimated_y + template_height
                    + refine_slack,
                ),
            )

            refined = match(
                frame_gray,
                template["gray"],
                template["mask"],
                min_threshold,
                window,

                # Na janela fina só interessa o melhor ponto.
                1,
            )

            results.extend(refined)

        return results

    def _match(
        self,
        image,
        template_image,
        mask,
        min_threshold,
        roi,
        max_matches,
        blocked=False,
    ):
        """matchTemplate numa região; devolve os máximos locais acima do threshold em coordenada absoluta da imagem."""

        x1, y1, x2, y2 = roi

        template_height, template_width = (
            template_image.shape[:2]
        )

        if (
            x2 - x1 < template_width
            or y2 - y1 < template_height
        ):
            return []

        if blocked and self.block_regions:
            # Particiona posições possíveis do canto do template, não a
            # imagem: cada região inclui apenas janelas sem tocar BLOCKs.
            positions = [(x1, y1, x2 - template_width + 1, y2 - template_height + 1)]
            image_height, image_width = image.shape[:2]
            for bx, by, bw, bh in self.block_regions:
                forbidden = (
                    int(bx * image_width) - template_width + 1,
                    int(by * image_height) - template_height + 1,
                    math.ceil((bx + bw) * image_width),
                    math.ceil((by + bh) * image_height),
                )
                remaining = []
                for left, top, right, bottom in positions:
                    ix1, iy1 = max(left, forbidden[0]), max(top, forbidden[1])
                    ix2, iy2 = min(right, forbidden[2]), min(bottom, forbidden[3])
                    if ix1 >= ix2 or iy1 >= iy2:
                        remaining.append((left, top, right, bottom))
                        continue
                    remaining.extend(
                        rect for rect in (
                            (left, top, right, iy1), (left, iy2, right, bottom),
                            (left, iy1, ix1, iy2), (ix2, iy1, right, iy2),
                        ) if rect[0] < rect[2] and rect[1] < rect[3]
                    )
                positions = remaining
            hits = []
            for left, top, right, bottom in positions:
                hits.extend(self._match(
                    image, template_image, mask, min_threshold,
                    (left, top, right + template_width - 1, bottom + template_height - 1),
                    max_matches,
                ))
            hits.sort(key=lambda hit: hit[2], reverse=True)
            selected = []
            for hit in hits:
                if not any(
                    abs(hit[0] - other[0]) < template_width * 0.5
                    and abs(hit[1] - other[1]) < template_height * 0.5
                    for other in selected
                ):
                    selected.append(hit)
                    if len(selected) >= max_matches:
                        break
            return selected

        region = image[y1:y2, x1:x2]

        # Máscara só é suportada em TM_CCORR_NORMED/TM_SQDIFF; sem máscara
        # mantemos TM_CCOEFF_NORMED para não mudar a escala dos thresholds.
        if mask is not None:

            result = cv2.matchTemplate(
                region,
                template_image,
                cv2.TM_CCORR_NORMED,
                mask=mask,
            )

        else:

            result = cv2.matchTemplate(
                region,
                template_image,
                cv2.TM_CCOEFF_NORMED,
            )

        # copy=False: sem isto cada match aloca outra cópia do mapa de
        # resposta, que no caminho sem estágio grosso tem o tamanho da tela.
        result = np.nan_to_num(
            result,
            copy=False,
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )

        # Máximo bruto antes do corte — é a informação que o threshold
        # esconde e que o diagnóstico precisa.
        if DETECTOR_DEBUG_MISSES and result.size:

            if self._debug_category is not None:

                self._best[self._debug_category] = max(
                    self._best.get(self._debug_category, 0.0),
                    float(result.max()),
                )

        if max_matches == 1:

            _, confidence, _, location = cv2.minMaxLoc(result)

            if confidence < min_threshold:
                return []

            return [
                (
                    x1 + location[0],
                    y1 + location[1],
                    confidence,
                )
            ]

        ys, xs = np.where(result >= min_threshold)

        if len(xs) == 0:
            return []

        confidences = result[ys, xs]

        # Melhores primeiro, para a supressão manter o bom.
        order = np.argsort(-confidences)

        hits = []

        for index in order:

            x = int(xs[index]) + x1
            y = int(ys[index]) + y1

            confidence = float(confidences[index])

            # Descarta vizinho do mesmo pico.
            if any(
                abs(x - other_x) < template_width * 0.5
                and abs(y - other_y) < template_height * 0.5
                for other_x, other_y, _ in hits
            ):
                continue

            hits.append((x, y, confidence))

            if len(hits) >= max_matches:
                break

        return hits

    def _report_misses(self, wanted, detections):
        """Por categoria não encontrada, o melhor match visto: F:0.931/0.98 = threshold cortou (baixe o threshold); F:0.412/0.98 = template não parece com a tela (threshold não ajuda)."""

        agora = time.monotonic()

        if agora - self._debug_at < DETECTOR_DEBUG_INTERVAL:
            return

        self._debug_at = agora

        encontradas = {d["category"] for d in detections}

        procuradas = (
            wanted
            if wanted is not None
            else {t["category"] for t in self.templates}
        )

        faltando = sorted(procuradas - encontradas)

        if not faltando:

            # Apaga o relatório anterior: texto de problema
            # já resolvido é pior que texto nenhum.
            self._miss_text = ""
            self._miss_at = agora

            return

        partes = []

        for categoria in faltando:

            corte = self.category_thresholds.get(
                categoria,
                self.threshold,
            )

            forma = self._best.get(categoria)
            cor = self._best_color.get(categoria)

            texto = f"{categoria} F:"
            texto += "-" if forma is None else f"{forma:.3f}"
            texto += f"/{corte:.2f}"

            # Cor só quando o formato passou: senão a
            # comparação de cor nem aconteceu, e um "C:-"
            # pareceria falha.
            if cor is not None:
                limite_cor = CATEGORY_COLOR_THRESHOLDS.get(
                    categoria,
                    self.color_threshold,
                )
                texto += (
                    f" C:{cor:.3f}"
                    f"/{limite_cor:.2f}"
                )

            # Sem escala promovida, o pico acima é de UMA escala das cinco:
            # ler "0.412" como "o template não parece com a tela" seria
            # errado, pode ser só a escala que ainda não foi sondada.
            if self._em_sonda(categoria):
                texto += " ~sonda"

            partes.append(texto)

        self._miss_text = "  ".join(partes)
        self._miss_at = agora

        logger.info(
            t("messages.detection_miss_report"),
            self._miss_text,
        )

    def miss_report(self):
        """Último relatório, ou "" se ausente ou velho demais (texto de minutos atrás pareceria atual no painel)."""

        if not DETECTOR_DEBUG_MISSES or not self._miss_text:
            return ""

        if (
            time.monotonic() - self._miss_at
            > DETECTOR_DEBUG_INTERVAL * 3
        ):
            return ""

        return self._miss_text

    def _suppress(self, detections):
        """Mantém, por categoria, a melhor detecção de cada grupo de caixas sobrepostas."""

        if len(detections) < 2:
            return detections

        by_category = {}

        for detection in detections:

            by_category.setdefault(
                detection["category"],
                [],
            ).append(detection)

        kept = []

        for group in by_category.values():

            group.sort(
                key=lambda item: item["confidence"],
                reverse=True,
            )

            for candidate in group:

                overlapped = any(
                    self._iou(candidate, chosen) > NMS_IOU
                    for chosen in kept
                    if chosen["category"]
                    == candidate["category"]
                )

                if not overlapped:

                    kept.append(candidate)

        return kept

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

        if union <= 0:
            return 0.0

        return intersection / union

    # Cor por categoria: dá para ver o que é o que sem ler o texto.
    COLORS = {
        "food": (0, 220, 255),
        "upgrade": (0, 255, 0),
        "up_upgrade": (0, 200, 120),
        "up_food": (120, 255, 0),
        "new_point": (255, 120, 0),
        "box": (255, 0, 220),
        "close": (0, 0, 255),
        "plane": (255, 255, 0),
        "build": (100, 0, 220),
        "fly": (0, 150, 255),
        "delivery": (255, 0, 0),
        "accept_delivery": (0, 100, 255),
        "helper": (180, 0, 255),
        "invite_helper": (0, 180, 80),
        "gray_max": (128, 128, 128),
        "gray_coin": (90, 160, 200),
        "open_store": (255, 180, 0),
        "renovate_coin": (0, 255, 255),
    }

    DEFAULT_COLOR = (160, 0, 200)

    # Cores do HUD
    HUD_OK = (0, 255, 0)
    HUD_BAD = (0, 0, 255)
    HUD_NEUTRAL = (255, 255, 255)

    def _hud_text(self, output, text, y, color, scale=0.8):
        """Texto com contorno escuro, legível sobre qualquer fundo do jogo."""

        for thickness, text_color in (
            (5, (0, 0, 0)),
            (2, color),
        ):

            cv2.putText(
                output,
                text,
                (20, y),
                cv2.FONT_HERSHEY_SIMPLEX,
                scale,
                text_color,
                thickness,
                cv2.LINE_AA,
            )

    def _layout_label(self, detection):
        """Primeira linha do rótulo: de qual layout veio o template que casou."""

        origem = detection.get("origin")
        source = detection.get("source")

        # Detecção que não veio de template (IA/bot_ai.py usa o modelo e não
        # preenche origin) não tem layout para mostrar.
        if origem not in ("default", "override"):
            return ""

        if origem == "override":
            return ""

        # No default a resolução é procedência: diz em qual tela o recorte
        # foi tirado, não em qual ele casou.
        return t("messages.default_source", source=source) if source else t("messages.default_label")

    def draw(self, frame, detections, stats=None, scale=1.0):
        """stats: capture_fps, detect_fps, detect_ms, lag, battery, cycle — chaves ausentes não aparecem. `scale` reconverte detecções (em coords de frame cheio) para o frame reduzido que chega aqui, senão as caixas aparecem fora de lugar."""

        output = frame

        output_height, output_width = output.shape[:2]
        for index, (x, y, width, height) in enumerate(self.block_regions, 1):
            x1 = int(x * output_width)
            y1 = int(y * output_height)
            x2 = int(math.ceil((x + width) * output_width))
            y2 = int(math.ceil((y + height) * output_height))
            blocked = output[y1:y2, x1:x2]
            if blocked.size:
                color = (20, 20, 180) if blocked.ndim == 3 else 80
                red = np.full_like(blocked, color)
                cv2.addWeighted(red, 0.35, blocked, 0.65, 0, blocked)
            cv2.rectangle(output, (x1, y1), (x2, y2), (30, 30, 230), 2)
            cv2.putText(
                output, t("messages.block_label", index=index), (x1 + 6, min(y2 - 6, y1 + 24)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (230, 230, 255), 2, cv2.LINE_AA,
            )

        for detection in detections:

            x = int(detection["x"] * scale)
            y = int(detection["y"] * scale)

            width = int(detection["width"] * scale)
            height = int(detection["height"] * scale)

            category = detection["category"]

            color = self.COLORS.get(
                category,
                self.DEFAULT_COLOR,
            )

            cv2.rectangle(
                output,
                (x, y),
                (x + width, y + height),
                color,
                3,
            )

            if not SHOW_DETECTION_LABELS:
                continue

            # Em food o nome do item vale mais que a categoria (são 70+
            # templates numa categoria só); nas outras a categoria já diz tudo.
            from_model = detection.get("name", "").startswith("modelo:")
            if category == "food" and not from_model:
                rotulo = self._base_name(detection["name"]).removesuffix(".png")
            else:
                rotulo = category

            linhas = [
                linha
                for linha in (
                    self._layout_label(detection),
                    (
                        t("messages.ai_match_label", category=rotulo, confidence=detection['confidence'])
                        if from_model else
                        t("messages.match_label", category=rotulo, confidence=detection['confidence'], color=detection.get('color_similarity', 0.0))
                    ),
                )
                if linha
            ]

            # Empilha acima da caixa; o piso mantém as duas na tela sem
            # uma escrever em cima da outra.
            primeira_y = max(y - 32, 16)

            for indice, linha in enumerate(linhas):

                # Contorno escuro + texto colorido.
                for thickness, text_color in (
                    (5, (0, 0, 0)),
                    (1, color),
                ):

                    cv2.putText(
                        output,
                        linha,
                        (x, primeira_y + indice * 18),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.5,
                        text_color,
                        thickness,
                        cv2.LINE_AA,
                    )

        if not stats:
            return output

        y = 50

        mode = stats.get("detector_mode", "templates")
        mode_label = {
            "ai": t("messages.ai_mode"),
            "template_discovery": t("messages.template_discovery_mode"),
        }.get(mode, t("messages.template_mode"))
        self._hud_text(output, mode_label, y, self.HUD_NEUTRAL)
        y += 40
        if mode == "ai" and stats.get("model"):
            self._hud_text(output, str(stats["model"])[:70], y, self.HUD_NEUTRAL, scale=0.5)
            y += 30

        # Dois números distintos de propósito: a captura pode ir a 60 fps
        # enquanto o detector faz 3 passadas por segundo — quem manda na
        # reação do bot é o detector.
        if SHOW_FPS:

            capture_fps = stats.get("capture_fps")

            if capture_fps is not None:

                self._hud_text(
                    output,
                    t("messages.capture_fps", capture_fps=capture_fps),
                    y,
                    self.HUD_NEUTRAL,
                )

                y += 40

            detect_fps = stats.get("detect_fps")

            if detect_fps is not None:

                label = t("messages.detector_fps", detect_fps=detect_fps)

                detect_ms = stats.get("detect_ms")

                if detect_ms:

                    label += t("messages.detection_time", detect_ms=detect_ms)

                # Abaixo de 1/MAX_DETECTION_AGE as detecções já nascem velhas
                # e a StateMachine para de clicar — mesmo limite da checagem de idade.
                floor = (
                    1.0 / MAX_DETECTION_AGE
                    if MAX_DETECTION_AGE
                    else 0.0
                )

                self._hud_text(
                    output,
                    label,
                    y,
                    self.HUD_OK
                    if detect_fps >= floor
                    else self.HUD_BAD,
                )

                y += 40

        # Sem isso, detecção atrasada parece detecção errada.
        lag = stats.get("lag")

        if SHOW_DETECTION_LAG and lag is not None:

            limit = (
                MAX_DETECTION_AGE
                if MAX_DETECTION_AGE
                else 1.0
            )

            self._hud_text(
                output,
                t("messages.detection_lag", value_1=lag * 1000),
                y,
                self.HUD_OK
                if lag <= limit * 0.5
                else self.HUD_BAD,
            )

            y += 40

        # Sessão que morre por bateria descarregada não deixa rastro no log — o bot só para de agir.
        battery = stats.get("battery")

        if SHOW_BATTERY and battery:

            level, charging, age = battery

            if level is not None:

                label = t("messages.battery_hud", level=level)

                if charging:
                    label += t("messages.charging_hud")

                # Leitura velha é pior que ausente (parece atual); passar do
                # dobro do intervalo é sinal de adb travado.
                elif age > BATTERY_POLL_INTERVAL * 2:
                    label += t("messages.battery_age_hud", age=age)

                self._hud_text(
                    output,
                    label,
                    y,
                    self.HUD_OK
                    if charging or level > BATTERY_WARNING_LEVEL
                    else self.HUD_BAD,
                )

                y += 40

        # Tempo corrido entre reformas é o único número do HUD que mede
        # progresso (os FPS só dizem que a visão está saudável).

        # Sem "estado", "não detectou" e "não procurou" ficam idênticos no
        # overlay; com filtro por estado, saber qual estado e quantos
        # templates explica um overlay vazio.
        estado = stats.get("state")

        if estado:

            label = t("messages.state_hud", estado=estado)

            procurados = stats.get("searched")

            if procurados is not None:

                # "12/430" em vez de "12": com sonda de escala e teto por
                # categoria a passada olha de propósito uma fração da lista,
                # e só "12" pareceria detector quebrado.
                na_lista = stats.get("searchable")
                search_label = t("messages.regions_label") if mode == "ai" else t("messages.templates")

                label += (
                    f"  ({procurados} {search_label})"
                    if not na_lista
                    else f"  ({procurados}/{na_lista} {search_label})"
                )

            self._hud_text(
                output,
                label,
                y,
                self.HUD_NEUTRAL,
            )

            y += 40

        # Quantos defaults já têm equivalente na pasta desta resolução:
        # é o que diz se a cobertura do device está completa (e, quando
        # não está, que a busca ainda depende do default reescalado).
        coverage = stats.get("coverage")

        if coverage:

            cobertos, total = coverage

            self._hud_text(
                output,
                t("messages.resolution_template_count", cobertos=cobertos, total=total),
                y,
                self.HUD_OK
                if total and cobertos >= total
                else self.HUD_NEUTRAL,
            )

            y += 40

        # Zero detecções em vermelho — exceto durante settle, onde o worker
        # pula frames de propósito e isso não é um defeito.
        quantas = stats.get("detections")

        aguardando = stats.get("waiting_settle")

        if quantas is not None:

            label = t("messages.detection_count", quantas=quantas)

            if aguardando:
                label += t("messages.waiting_screen_settle")

            self._hud_text(
                output,
                label,
                y,
                self.HUD_NEUTRAL
                if aguardando
                else (
                    self.HUD_OK if quantas else self.HUD_BAD
                ),
            )

            y += 40

        # Thread do detector morrer tem o mesmo sintoma de tudo o mais (bot
        # parado) — aqui ela fala.
        erro = stats.get("vision_error")

        if erro:

            self._hud_text(
                output,
                t("messages.vision_error_hud", value_1=erro[:48]),
                y,
                self.HUD_BAD,
                scale=0.6,
            )

            y += 40

        cycle = stats.get("cycle")

        if SHOW_CYCLE_TIME and cycle:

            corrido, ultimo, quantos = cycle

            label = t("messages.renovation_hud", quantos=quantos, value_2=formata_duracao(corrido))

            if ultimo is not None:
                label += t("messages.last_cycle_hud", value_1=formata_duracao(ultimo))

            # Vermelho só quando há com o que comparar: sem
            # ciclo anterior, "demorado" não quer dizer nada.
            travado = (
                ultimo is not None
                and corrido > ultimo * CYCLE_STALL_FACTOR
            )

            self._hud_text(
                output,
                label,
                y,
                self.HUD_BAD if travado else self.HUD_NEUTRAL,
            )

        return output
