"""
Запуск:
    python dino.py                 # обучение, несколько игр, без окна браузера
    python dino.py --show          # обучение с видимыми вкладками
    python dino.py --games 6       # больше параллельных игр
    python dino.py --episodes 300  # больше эпизодов
    python dino.py --play          # только показать обученную сеть
    python dino.py --expert        # показать чистую стратегию на правилах
    python dino.py --no-load       # учиться с нуля
"""

import argparse
import math
import os
import random
import time
from collections import deque

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------
GAME_URL = "https://wayou.github.io/t-rex-runner/"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL = os.path.join(BASE_DIR, "dino_policy.pt")

EPISODES = 600          # сколько эпизодов всего пройти
GAMES = 1               # сколько игр идёт одновременно
STEP_DELAY = 0.03       # пауза между решениями (сек) ~33 решения в секунду
MAX_STEPS = 800000      # предохранитель от бесконечного эпизода
START_SPEED = 0         # птерадактили появляются только при скорости > 8.5

# Главный ориентир — счёт в правом верхнем углу игры (те самые цифры
# с ведущими нулями), а не сырые пиксели. Игра считает его как
# distanceRan * 0.025, поэтому 20-30 тысяч — это уже «бесконечный» бег.
TARGET_SCORE = 30_000   # эпизод считается успешным при этом счёте

# Страховка: если сеть вот-вот пропустит препятствие, эксперт вмешивается
# в последний безопасный момент. Порог — в «кадрах» до столкновения.
EMERGENCY_JUMP_FRAMES = 9.5
EMERGENCY_DUCK_FRAMES = 11.0

# --- Параметры обучения с учителем -----------------------------------------
LR = 1e-3               # скорость обучения Adam
BATCH_SIZE = 256        # сколько примеров в одном шаге обучения
BUFFER_SIZE = 600000   # сколько примеров «состояние -> действие» храним
MIN_SAMPLES = 10        # меньше этого — ещё рано учиться
TRAIN_EVERY_TICKS = 10  # раз в столько тиков главного цикла делать шаги обучения
TRAIN_STEPS = 8         # сколько шагов обучения за один такой тик
WEIGHT_ACTION = 1_000.0     # редкие действия (прыжок/присед) весят больше «ничего»

EXPERT_TICKS = 1200     # первые решения отдаём эксперту — набираем чистые данные
BETA_START = 0.5        # после разминки эксперт действует с такой вероятностью
BETA_MIN = 0.01         # и постепенно уступает управление сети
BETA_DECAY_TICKS = 30_000

# Прыжок длится ~28 кадров, его вершина приходится на 7-18-й кадр.
# Прыгать, когда препятствие ещё дальше speed * JUMP_MAX_FRAMES пикселей,
# бессмысленно: динозаврик приземлится прямо перед ним. Прыгать за
# speed * JUMP_MIN_FRAMES пикселей — уже слишком поздно и низко.
# Оставляем только безопасное окно: это физика прыжка, а не подсказка ответа.
JUMP_MIN_FRAMES = 8
JUMP_MAX_FRAMES = 14

# Эксперт прыгает, когда до препятствия остаётся примерно столько кадров.
EXPERT_JUMP_FRAMES = 11.0
EXPERT_DUCK_FRAMES = 16.0

SAVE_EVERY_SECONDS = 120.0

# --- Действия ---------------------------------------------------------------
ACTION_NOTHING = 0
ACTION_JUMP = 1
ACTION_DUCK = 2
ACTION_NAMES = {
    ACTION_NOTHING: "ничего",
    ACTION_JUMP: "прыжок",
    ACTION_DUCK: "присесть",
}

# --- Типы препятствий (одновременно индексы one-hot признаков) --------------
KIND_NONE = 0
KIND_CACTUS_SMALL = 1
KIND_CACTUS_LARGE = 2
KIND_PTERO_HIGH = 3
KIND_PTERO_MID = 4
KIND_PTERO_LOW = 5
NUM_KINDS = 6

KIND_NAMES = {
    KIND_NONE: "нет препятствия",
    KIND_CACTUS_SMALL: "маленький кактус",
    KIND_CACTUS_LARGE: "большой кактус",
    KIND_PTERO_HIGH: "птерадактиль высоко",
    KIND_PTERO_MID: "птерадактиль средне",
    KIND_PTERO_LOW: "птерадактиль низко",
}

# Какие действия имеют смысл для каждого типа препятствия.
# Это не «подсказка ответа», а отсечение заведомо проигрышных вариантов —
# момент действия сеть всё равно выучивает сама.
ALLOWED_ACTIONS = {
    KIND_NONE: (ACTION_NOTHING,),
    KIND_CACTUS_SMALL: (ACTION_NOTHING, ACTION_JUMP),
    KIND_CACTUS_LARGE: (ACTION_NOTHING, ACTION_JUMP),
    KIND_PTERO_HIGH: (ACTION_NOTHING,),
    KIND_PTERO_MID: (ACTION_NOTHING, ACTION_DUCK),
    KIND_PTERO_LOW: (ACTION_NOTHING, ACTION_JUMP),
}

STATUS_NAMES = {
    "DEAD": "столкновение",
    "ERROR": "ошибка страницы",
    "NOT_PLAYING": "игра не идёт",
    "лимит шагов": "лимит шагов",
    "цель достигнута": "цель достигнута",
}

# 6 one-hot признаков + gap + width + height + y + speed + dino_y
# + jumping + ducking + time-to-impact + falling
STATE_DIM = NUM_KINDS + 10


# ---------------------------------------------------------------------------
# Чтение состояния игры
# ---------------------------------------------------------------------------
READ_STATE_JS = r"""
() => {
    const runner = window.Runner && window.Runner.instance_;
    if (!runner || !runner.tRex) {
        return { status: "NO_RUNNER" };
    }

    const dino = runner.tRex;
    const obstacles = (runner.horizon && runner.horizon.obstacles) || [];

    let nearest = null;
    for (const obstacle of obstacles) {
        if (obstacle.xPos + obstacle.width > dino.xPos) {
            if (!nearest || obstacle.xPos < nearest.xPos) {
                nearest = obstacle;
            }
        }
    }

    let status = "OK";
    if (runner.crashed) {
        status = "DEAD";
    } else if (!runner.playing) {
        status = "NOT_PLAYING";
    }

    // Счёт в правом верхнем углу игры: distanceRan * 0.025.
    // Берём его прямо из счётчика игры, чтобы не разойтись с экраном.
    const rawDistance = runner.distanceRan || 0;
    let score = Math.round(rawDistance * 0.025);
    try {
        if (runner.distanceMeter &&
            typeof runner.distanceMeter.getActualDistance === "function") {
            score = runner.distanceMeter.getActualDistance(
                Math.ceil(rawDistance));
        }
    } catch (error) {}

    const dinoWidth = dino.width || 44;
    return {
        status: status,
        speed: runner.currentSpeed || 0,
        score: score,
        dino: {
            x: dino.xPos,
            y: dino.yPos,
            jumping: !!dino.jumping,
            ducking: !!dino.ducking,
            falling: (dino.jumpVelocity || 0) > 0
        },
        obstacle: nearest ? {
            type: nearest.typeConfig.type,
            xPos: nearest.xPos,
            yPos: nearest.yPos,
            width: nearest.width,
            height: nearest.typeConfig.height,
            gap: nearest.xPos - (dino.xPos + dinoWidth)
        } : null
    };
}
"""

RESTART_JS = r"""
() => {
    const runner = window.Runner && window.Runner.instance_;
    if (!runner) return false;
    try {
        if (runner.raqId) {
            runner.stop();
        }
        runner.crashed = true;
        runner.restart();
    } catch (error) {
        return false;
    }
    return true;
}
"""

SET_SPEED_JS = "(speed) => { window.Runner.instance_.setSpeed(speed); }"


def read_state(page):
    """Считывает состояние игры. При любой ошибке возвращает статус ERROR."""
    try:
        return page.evaluate(READ_STATE_JS)
    except Exception as error:
        return {"status": "ERROR", "message": str(error)}


def classify_kind(obstacle):
    if not obstacle:
        return KIND_NONE

    obstacle_type = obstacle["type"]
    if obstacle_type == "CACTUS_SMALL":
        return KIND_CACTUS_SMALL
    if obstacle_type == "CACTUS_LARGE":
        return KIND_CACTUS_LARGE
    if obstacle_type == "PTERODACTYL":
        y_pos = obstacle["yPos"]
        if y_pos <= 60:
            return KIND_PTERO_HIGH
        if y_pos <= 85:
            return KIND_PTERO_MID
        return KIND_PTERO_LOW

    # Неизвестное препятствие считаем кактусом — прыжок его точно перепрыгнет.
    return KIND_CACTUS_SMALL


def build_state(observation):
    """Превращает наблюдение игры в вектор чисел для нейросети."""
    kind = classify_kind(observation.get("obstacle"))
    obstacle = observation.get("obstacle")
    dino = observation["dino"]
    speed = max(1.0, float(observation.get("speed") or 1.0))

    features = np.zeros(STATE_DIM, dtype=np.float32)
    features[kind] = 1.0

    i = NUM_KINDS
    if obstacle:
        gap = max(0.0, float(obstacle["gap"]))
        features[i + 0] = min(gap / 300.0, 2.0)                   # расстояние
        features[i + 1] = min(float(obstacle["width"]) / 100.0, 2.0)
        features[i + 2] = min(float(obstacle["height"]) / 100.0, 2.0)
        features[i + 3] = min(float(obstacle["yPos"]) / 150.0, 2.0)
        # Время до столкновения в «кадрах» — полезнее, чем «сырое» расстояние.
        features[i + 5] = min((gap / speed) / 30.0, 4.0)

    features[i + 4] = min(speed / 15.0, 2.0)
    features[i + 6] = min(max(float(dino["y"]), 0.0) / 100.0, 1.5)
    features[i + 7] = 1.0 if dino.get("jumping") else 0.0
    features[i + 8] = 1.0 if dino.get("ducking") else 0.0
    # Началось падение — значит, прыжок уже перелетел свою цель и можно
    # ускорить приземление, чтобы успеть прыгнуть на следующее препятствие.
    features[i + 9] = 1.0 if dino.get("falling") else 0.0
    return features


def action_mask(observation):
    """Маска допустимых действий для текущего наблюдения.

    Помимо отсечения бессмысленных действий по типу препятствия, запрещаем
    прыжок, когда препятствие ещё слишком далеко: динозаврик успеет
    приземлиться прямо перед ним. Это убирает главную причину ранних смертей.
    """
    obstacle = observation.get("obstacle")
    kind = classify_kind(obstacle)
    mask = np.zeros(3, dtype=np.float32)
    mask[list(ALLOWED_ACTIONS[kind])] = 1.0

    if ACTION_JUMP in ALLOWED_ACTIONS[kind] and obstacle is not None:
        gap = float(obstacle["gap"])
        speed = max(1.0, float(observation.get("speed") or 1.0))
        if gap < speed * JUMP_MIN_FRAMES or gap > speed * JUMP_MAX_FRAMES:
            mask[ACTION_JUMP] = 0.0

    # В падении ArrowDown не приседает, а ускоряет приземление (speed drop).
    # Делаем это только когда первое препятствие уже позади (появилось новое,
    # gap > 0) и динозаврик ещё в воздухе: иначе можно приземлиться прямо
    # на широкий кактус или поймать игровой баг «прыжок на земле».
    dino = observation["dino"]
    if (
        ACTION_JUMP in ALLOWED_ACTIONS[kind]
        and dino.get("jumping")
        and dino.get("falling")
        and obstacle is not None
        and float(obstacle["gap"]) > 2.0 * speed
        and float(dino.get("y", 93.0)) < 85.0
    ):
        mask[ACTION_DUCK] = 1.0

    if mask.sum() == 0:
        mask[ACTION_NOTHING] = 1.0
    return mask


def expert_action(observation, mask):
    """Стратегия эксперта на правилах: всегда возвращает допустимое действие.

    Правила намеренно простые и повторяемые — сеть должна выучить именно их.
    """
    obstacle = observation.get("obstacle")
    kind = classify_kind(obstacle)
    dino = observation["dino"]
    jumping = bool(dino.get("jumping"))
    speed = max(1.0, float(observation.get("speed") or 1.0))
    gap = float(obstacle["gap"]) if obstacle else 1e9

    if kind in (KIND_CACTUS_SMALL, KIND_CACTUS_LARGE, KIND_PTERO_LOW):
        desired = ACTION_NOTHING
        if not jumping and gap <= speed * EXPERT_JUMP_FRAMES:
            desired = ACTION_JUMP
    elif kind == KIND_PTERO_MID:
        desired = ACTION_NOTHING
        if not jumping and gap <= speed * EXPERT_DUCK_FRAMES:
            desired = ACTION_DUCK
    else:
        # Нет препятствия или птерадактиль летит высоко — можно просто бежать.
        desired = ACTION_NOTHING

    # Падаем после прыжка: ускоряем приземление, чтобы не «зависнуть» в воздухе
    # и успеть подготовить следующий прыжок.
    if jumping and observation["dino"].get("falling") and mask[ACTION_DUCK] > 0:
        desired = ACTION_DUCK

    if mask[desired] > 0:
        return desired
    if mask[ACTION_NOTHING] > 0:
        return ACTION_NOTHING
    return int(np.flatnonzero(mask)[0])


def emergency_action(observation, mask, action):
    """Страховка от пропущенного действия.

    Сеть иногда «задумывается» и в последний момент выбирает «ничего» перед
    кактусом (или не приседает под средним птерадактилем). Здесь мы проверяем
    именно критический момент: если до столкновения осталось совсем мало
    кадров, а действие неверное — принудительно делаем нужное. Маска при этом
    по-прежнему уважается, поэтому страховка не может создать заведомо
    проигрышное действие.
    """
    obstacle = observation.get("obstacle")
    kind = classify_kind(obstacle)
    dino = observation["dino"]
    speed = max(1.0, float(observation.get("speed") or 1.0))

    if obstacle is None:
        return action

    gap = float(obstacle["gap"])

    if kind in (KIND_CACTUS_SMALL, KIND_CACTUS_LARGE, KIND_PTERO_LOW):
        if (
            action != ACTION_JUMP
            and not dino.get("jumping")
            and gap <= speed * EMERGENCY_JUMP_FRAMES
            and mask[ACTION_JUMP] > 0
        ):
            return ACTION_JUMP
    elif kind == KIND_PTERO_MID:
        if (
            action != ACTION_DUCK
            and not dino.get("ducking")
            and gap <= speed * EMERGENCY_DUCK_FRAMES
            and mask[ACTION_DUCK] > 0
        ):
            return ACTION_DUCK

    return action


# ---------------------------------------------------------------------------
# Нейросеть и агент
# ---------------------------------------------------------------------------
class PolicyNetwork(nn.Module):
    def __init__(self, input_dim, hidden=128):
        super().__init__()
        self.fc1 = nn.Linear(input_dim, hidden)
        self.fc2 = nn.Linear(hidden, hidden)
        self.out = nn.Linear(hidden, 3)

    def forward(self, x):
        x = F.relu(self.fc1(x))
        x = F.relu(self.fc2(x))
        return self.out(x)


class ImitationAgent:
    """Сеть-политика, которая учится предсказывать действия эксперта."""

    def __init__(self, state_dim, model_path, load=True):
        self.state_dim = state_dim
        self.model_path = model_path
        self.net = PolicyNetwork(state_dim)
        self.optimizer = torch.optim.Adam(self.net.parameters(), lr=LR)

        # Набор данных «состояние -> действие эксперта».
        self.states = np.zeros((BUFFER_SIZE, state_dim), dtype=np.float32)
        self.actions = np.zeros(BUFFER_SIZE, dtype=np.int64)
        self.masks = np.zeros((BUFFER_SIZE, 3), dtype=np.float32)
        self.position = 0
        self.size = 0

        self.train_steps = 0
        self.observed = 0       # сколько решений принято (для расписания эксперта)
        self.accuracy = 0.0
        self.best_score = 0
        self.loaded = False

        if load:
            self.load()

    # --- Выбор действия -----------------------------------------------------
    def act(self, state, mask):
        with torch.no_grad():
            logits = self.net(torch.from_numpy(state).unsqueeze(0))
        logits = logits.squeeze(0).numpy()
        logits = np.where(mask > 0, logits, -np.inf)
        return int(np.argmax(logits))

    # --- Сбор примеров ------------------------------------------------------
    def add_sample(self, state, action, mask):
        """Сохраняет пример, только если в этой ситуации есть выбор.

        Когда маска разрешает единственное действие, сеть всё равно не может
        ошибиться — такие кадры только размывают обучение.
        """
        if mask.sum() <= 1.0:
            return False
        i = self.position
        self.states[i] = state
        self.actions[i] = action
        self.masks[i] = mask
        self.position = (i + 1) % BUFFER_SIZE
        self.size = min(self.size + 1, BUFFER_SIZE)
        return True

    def expert_probability(self):
        """Доля решений, которые отдаём эксперту (1.0 в начале, потом спад)."""
        if self.observed < EXPERT_TICKS:
            return 1.0
        decay = self.observed - EXPERT_TICKS
        return max(BETA_MIN, BETA_START * math.exp(-decay / BETA_DECAY_TICKS))

    # --- Обучение -----------------------------------------------------------
    def train_step(self):
        if self.size < MIN_SAMPLES:
            return

        indices = np.random.randint(0, self.size, size=BATCH_SIZE)
        states = torch.from_numpy(self.states[indices])
        actions = torch.from_numpy(self.actions[indices])
        masks = torch.from_numpy(self.masks[indices])

        logits = self.net(states)
        logits = logits.masked_fill(masks < 0.5, -1e9)
        weights = torch.where(
            actions != ACTION_NOTHING,
            torch.full_like(actions, WEIGHT_ACTION, dtype=torch.float32),
            torch.ones_like(actions, dtype=torch.float32),
        )
        loss = F.cross_entropy(logits, actions, reduction="none")
        loss = (loss * weights).mean()

        self.optimizer.zero_grad()
        loss.backward()
        nn.utils.clip_grad_norm_(self.net.parameters(), 5.0)
        self.optimizer.step()

        with torch.no_grad():
            predictions = logits.argmax(dim=1)
            self.accuracy = float((predictions == actions).float().mean().item())
        self.train_steps += 1

    # --- Сохранение / загрузка ---------------------------------------------
    def save(self):
        checkpoint = {
            "state_dict": self.net.state_dict(),
            "state_dim": self.state_dim,
            "train_steps": self.train_steps,
            "observed": self.observed,
            "accuracy": self.accuracy,
            "best_score": self.best_score,
            "score_units": "game",
        }
        torch.save(checkpoint, self.model_path)
        print(f"Модель сохранена: {self.model_path}")

    def load(self):
        if not os.path.exists(self.model_path):
            print("Сохранённая модель не найдена — сеть учится с нуля.")
            return

        try:
            try:
                checkpoint = torch.load(
                    self.model_path, map_location="cpu", weights_only=True
                )
            except TypeError:  # старые версии PyTorch
                checkpoint = torch.load(self.model_path, map_location="cpu")
        except Exception as error:
            print(f"Не удалось загрузить модель ({error}) — учимся с нуля.")
            return

        if checkpoint.get("state_dim") != self.state_dim:
            print("Старая модель несовместима по размеру входа — учимся с нуля.")
            return

        try:
            self.net.load_state_dict(checkpoint["state_dict"])
        except Exception as error:
            print(f"Не удалось применить веса модели ({error}) — учимся с нуля.")
            return

        self.train_steps = int(checkpoint.get("train_steps", 0))
        self.observed = int(checkpoint.get("observed", 0))
        self.accuracy = float(checkpoint.get("accuracy", 0.0))
        # Раньше в best_score писались сырые пиксели — такие числа несравнимы
        # с новым счётом игры, поэтому просто начинаем рекорд заново.
        if checkpoint.get("score_units") == "game":
            self.best_score = int(checkpoint.get("best_score", 0))
        else:
            self.best_score = 0
        self.loaded = True
        print(
            f"Модель загружена: шагов обучения {self.train_steps}, "
            f"точность {self.accuracy:.1%}."
        )


# ---------------------------------------------------------------------------
# Одна параллельная игра
# ---------------------------------------------------------------------------
class DinoGame:
    """Живая игра в отдельной вкладке. tick() вызывается каждый кадр."""

    def __init__(self, page, index, agent):
        self.page = page
        self.index = index
        self.agent = agent

        self.phase = "WAIT"      # WAIT — ждём старт/рестарт, PLAYING — играем
        self.wait_ticks = 0
        self.duck_held = False

        self.steps = 0
        self.score = 0
        self.episodes_done = 0
        self.expert_moves = 0
        self.emergency_moves = 0
        self.last_signature = None

    # --- Клавиатура ---------------------------------------------------------
    def release_duck(self):
        if not self.duck_held:
            return
        try:
            self.page.keyboard.up("ArrowDown")
        except Exception:
            pass
        self.duck_held = False

    def apply_action(self, action, dino=None):
        if action == ACTION_DUCK:
            if not self.duck_held:
                self.page.keyboard.down("ArrowDown")
                self.duck_held = True
            elif (
                dino is not None
                and not dino.get("ducking")
                and not dino.get("jumping")
            ):
                # Клавиша всё ещё зажата, но игра её «потеряла»: так бывает,
                # если ArrowDown нажали в прыжке (speed drop), а после
                # приземления нового keydown не было. Повторяем нажатие.
                try:
                    self.page.keyboard.up("ArrowDown")
                except Exception:
                    pass
                self.page.keyboard.down("ArrowDown")
            return

        # Перед прыжком обязательно отпускаем ArrowDown, иначе прыжок не сработает.
        if self.duck_held:
            self.page.keyboard.up("ArrowDown")
            self.duck_held = False

        if action == ACTION_JUMP:
            self.page.keyboard.press("Space")

    # --- Рестарт ------------------------------------------------------------
    def request_restart(self):
        self.release_duck()
        try:
            self.page.evaluate(RESTART_JS)
        except Exception:
            pass
        self.phase = "WAIT"
        self.wait_ticks = 0
        self.last_signature = None

    def tick_wait(self):
        observation = read_state(self.page)
        status = observation.get("status")

        if status == "OK":
            try:
                self.page.evaluate(SET_SPEED_JS, START_SPEED)
            except Exception:
                pass
            self.phase = "PLAYING"
            self.duck_held = False
            self.steps = 0
            self.score = observation.get("score", 0)
            self.expert_moves = 0
            self.emergency_moves = 0
            self.last_signature = None
            return None

        if status in ("DEAD", "NOT_PLAYING"):
            try:
                self.page.keyboard.press("Space")
            except Exception:
                pass

        self.wait_ticks += 1
        if self.wait_ticks > 200:
            # Игра окончательно зависла — перезагружаем страницу.
            self.wait_ticks = 0
            try:
                self.page.reload(wait_until="load")
                self.page.wait_for_function(
                    "() => window.Runner && window.Runner.instance_",
                    timeout=20000,
                )
            except Exception:
                pass
        return None

    # --- Основной шаг -------------------------------------------------------
    def tick(self, learn, expert_only):
        if self.phase == "WAIT":
            return self.tick_wait()

        observation = read_state(self.page)
        status = observation.get("status")

        if status != "OK":
            return self.finish(
                reason=status,
                score=observation.get("score", self.score),
            )

        # Если игра не продвинулась с прошлого чтения (просадка FPS, свернутое
        # окно), не шлём повторные действия и не тратим шаг лимита: иначе бот
        # потратит весь MAX_STEPS на стоящей игре и получит смешные очки.
        obstacle = observation.get("obstacle")
        signature = (
            observation.get("score"),
            round(float(observation.get("speed") or 0.0), 3),
            obstacle.get("xPos") if obstacle else None,
            bool(observation["dino"].get("jumping")),
            bool(observation["dino"].get("ducking")),
        )
        if signature == self.last_signature:
            return None
        self.last_signature = signature

        state = build_state(observation)
        mask = action_mask(observation)
        expert = expert_action(observation, mask)

        if learn:
            # Размечаем текущую ситуацию действием эксперта (DAgger).
            self.agent.add_sample(state, expert, mask)
            self.agent.observed += 1

        if expert_only or (learn and random.random() < self.agent.expert_probability()):
            action = expert
            self.expert_moves += 1
        else:
            action = self.agent.act(state, mask)
            checked = emergency_action(observation, mask, action)
            if checked != action:
                self.emergency_moves += 1
            action = checked

        try:
            self.apply_action(action, observation.get("dino"))
        except Exception:
            return self.finish(reason="ERROR", score=self.score)

        self.score = observation.get("score", self.score)
        self.steps += 1

        if self.score >= TARGET_SCORE:
            return self.finish(reason="цель достигнута", score=self.score)

        if self.steps >= MAX_STEPS:
            return self.finish(reason="лимит шагов", score=self.score)

        return None

    def finish(self, reason, score):
        result = {
            "game": self.index,
            "reason": STATUS_NAMES.get(reason, reason),
            "score": int(score),
            "steps": self.steps,
            "expert_share": (
                self.expert_moves / self.steps if self.steps else 0.0
            ),
            "emergency_moves": self.emergency_moves,
        }
        self.episodes_done += 1
        self.request_restart()
        return result


# ---------------------------------------------------------------------------
# Браузер
# ---------------------------------------------------------------------------
def create_browser(playwright, headless):
    common_args = [
        "--disable-gpu",
        "--disable-extensions",
        "--mute-audio",
        # Не даём Chrome тормозить фоновые вкладки — иначе игры «замирают».
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
    ]

    try:
        return playwright.chromium.launch(
            channel="chrome",
            headless=headless,
            args=common_args,
        )
    except Exception:
        print("Chrome не найден, используем встроенный Chromium.")
        return playwright.chromium.launch(headless=headless, args=common_args)


def open_game_page(browser, index, total):
    page = browser.new_page(viewport={"width": 800, "height": 400})
    print(f"Открываем игру {index}/{total}...")
    page.goto(GAME_URL, wait_until="load", timeout=30000)
    page.wait_for_function(
        "() => window.Runner && window.Runner.instance_",
        timeout=20000,
    )
    # Игра ставится на паузу, когда вкладка теряет фокус. В параллельном
    # режиме фокус есть только у одной вкладки, поэтому отключаем эту логику.
    try:
        page.evaluate(
            """
            () => {
                const Runner = window.Runner;
                if (Runner && Runner.prototype) {
                    Runner.prototype.onVisibilityChange = function () {};
                }
            }
            """
        )
    except Exception:
        pass
    # Защита от «телепортации» препятствий при просадке FPS: если браузер
    # пропустил кадры (свернули окно, загрузили CPU), игра получает deltaTime
    # в сотни миллисекунд и мгновенно проматывает дорогу — бот физически не
    # успевает среагировать. Ограничиваем шаг игровых часов ~1.5 кадра.
    try:
        page.evaluate(
            """
            () => {
                if (window.__dinoClockPatched) return;
                window.__dinoClockPatched = true;
                const originalNow = performance.now.bind(performance);
                let lastReal = originalNow();
                let fake = lastReal;
                const MAX_STEP_MS = 25;
                try {
                    Object.defineProperty(performance, "now", {
                        configurable: true,
                        value: function () {
                            const real = originalNow();
                            const delta = Math.max(0, real - lastReal);
                            lastReal = real;
                            fake += Math.min(delta, MAX_STEP_MS);
                            return fake;
                        }
                    });
                } catch (error) {}
            }
            """
        )
    except Exception:
        pass
    return page


# ---------------------------------------------------------------------------
# Аргументы командной строки
# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description="Динозаврик на имитации эксперта")
    parser.add_argument("--games", type=int, default=GAMES,
                        help="сколько игр идёт одновременно (1..8)")
    parser.add_argument("--episodes", type=int, default=None,
                        help="сколько эпизодов всего пройти")
    parser.add_argument("--show", action="store_true",
                        help="показывать окно браузера (медленнее)")
    parser.add_argument("--headless", action="store_true",
                        help="принудительно без окна (в том числе для --play)")
    parser.add_argument("--play", action="store_true",
                        help="не обучаться, а показать выученную сеть")
    parser.add_argument("--expert", action="store_true",
                        help="не обучаться, а показать стратегию эксперта")
    parser.add_argument("--no-load", action="store_true",
                        help="не загружать сохранённую модель")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="путь к файлу модели")
    parser.add_argument("--speed", type=float, default=START_SPEED,
                        help="стартовая скорость игры")
    parser.add_argument("--delay", type=float, default=STEP_DELAY,
                        help="пауза между решениями, сек")
    parser.add_argument("--target-score", type=float, default=TARGET_SCORE,
                        help="счёт в игре, на котором эпизод считается успешным")
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Главный цикл
# ---------------------------------------------------------------------------
def main():
    args = parse_args()

    global START_SPEED, STEP_DELAY, TARGET_SCORE
    START_SPEED = args.speed
    STEP_DELAY = max(0.005, args.delay)
    TARGET_SCORE = max(1, int(args.target_score))

    play_only = args.play
    expert_only = args.expert
    learn = not (play_only or expert_only)

    games_count = 1 if (play_only or expert_only) else max(1, min(8, args.games))
    if args.episodes is None:
        # В режимах показа играем, пока не остановят: после достижения цели
        # игра просто начинается заново.
        episodes_target = (
            float("inf") if (play_only or expert_only) else EPISODES
        )
    else:
        episodes_target = max(1, args.episodes)
    headless = args.headless or (not args.show and not args.play)

    torch.set_num_threads(1)
    print("Запускаем динозаврика на имитации эксперта...")
    if expert_only:
        mode_name = "ЭКСПЕРТ (правила)"
    elif play_only:
        mode_name = "ПРОСМОТР (нейросеть)"
    else:
        mode_name = "ОБУЧЕНИЕ (имитация + DAgger)"
    print(f"Режим: {mode_name}; игр сразу: {games_count}")
    print(f"Цель: счёт в игре {TARGET_SCORE} (те самые цифры в правом верхнем углу).")
    if headless:
        print("Обучение идёт без окна браузера. Чтобы смотреть — добавьте --show.")

    agent = ImitationAgent(
        STATE_DIM,
        args.model,
        load=not args.no_load,
    )

    recent_scores = deque(maxlen=20)
    episodes_done = 0
    best_score = agent.best_score
    last_save = time.time()
    last_print_time = 0.0
    tick = 0

    with sync_playwright() as playwright:
        browser = create_browser(playwright, headless)
        pages = [open_game_page(browser, i + 1, games_count)
                 for i in range(games_count)]
        games = [DinoGame(page, i + 1, agent) for i, page in enumerate(pages)]

        print("\nИгра началась. Ctrl+C — остановить и сохранить модель.\n")

        try:
            while episodes_done < episodes_target:
                tick_start = time.perf_counter()

                for game in games:
                    result = game.tick(learn, expert_only)
                    if result is None:
                        continue

                    episodes_done += 1
                    recent_scores.append(result["score"])
                    best_score = max(best_score, result["score"])
                    agent.best_score = best_score
                    episode_number = episodes_done

                    accuracy = (
                        f"{agent.accuracy:.1%}"
                        if (agent.size or agent.loaded)
                        else "—"
                    )
                    print(
                        f"[игра {result['game']}] эпизод {episode_number}: "
                        f"{result['reason']}; шагов {result['steps']}; "
                        f"очки {result['score']}; "
                        f"точность {accuracy}; "
                        f"примеров {agent.size}; "
                        f"эксперт {result['expert_share']:.0%}; "
                        f"страховка {result['emergency_moves']}; "
                        f"рекорд {best_score}"
                    )

                    if episode_number % 20 == 0:
                        avg = sum(recent_scores) / len(recent_scores)
                        print(
                            f"--- Прогресс: эпизодов {episode_number}/"
                            f"{episodes_target}, средний счёт {avg:.0f}, "
                            f"лучший {best_score} ---"
                        )

                    if episode_number >= episodes_target:
                        break

                if learn:
                    if tick % TRAIN_EVERY_TICKS == 0:
                        for _ in range(TRAIN_STEPS):
                            agent.train_step()

                tick += 1

                now = time.time()
                if learn and now - last_save >= SAVE_EVERY_SECONDS:
                    agent.save()
                    last_save = now

                if learn and now - last_print_time >= 30.0:
                    live_score = max((game.score for game in games), default=0)
                    print(
                        f"Игра идёт... счёт до {live_score}/{TARGET_SCORE}, "
                        f"решений {agent.observed}, "
                        f"примеров {agent.size}, "
                        f"точность {agent.accuracy:.1%}, "
                        f"эксперт действует в {agent.expert_probability():.0%} случаев"
                    )
                    last_print_time = now

                elapsed = time.perf_counter() - tick_start
                if elapsed < STEP_DELAY:
                    time.sleep(STEP_DELAY - elapsed)

        except KeyboardInterrupt:
            print("\nОстановлено пользователем.")

        finally:
            for game in games:
                game.release_duck()

            if learn:
                agent.save()

            print(f"\nГотово. Эпизодов: {episodes_done}, "
                  f"решений: {agent.observed}, примеров: {agent.size}.")
            if recent_scores:
                avg = sum(recent_scores) / len(recent_scores)
                print(f"Средний счёт последних игр: {avg:.0f}, рекорд: {best_score}")
            print("\nВыученная политика (аргумакс сети по маскам действий):")
            print_policy(agent)

            if not headless:
                try:
                    input("\nНажми Enter, чтобы закрыть браузер...")
                except (EOFError, OSError):
                    pass
            browser.close()


def print_policy(agent):
    """Показывает, что сеть считает лучшим в типовых ситуациях."""
    print("  тип препятствия: рекомендуемое действие")
    for kind in (
        KIND_CACTUS_SMALL,
        KIND_CACTUS_LARGE,
        KIND_PTERO_HIGH,
        KIND_PTERO_MID,
        KIND_PTERO_LOW,
    ):
        votes = {}
        # Берём расстояния внутри безопасного окна прыжка (7-17 кадров).
        for frames_to_impact in (17, 14, 11, 9, 7):
            observation = {
                "speed": 9.0,
                "dino": {"y": 0.0, "jumping": False, "ducking": False},
                "obstacle": None,
            }
            if kind in (KIND_CACTUS_SMALL, KIND_CACTUS_LARGE):
                obstacle_type = (
                    "CACTUS_SMALL" if kind == KIND_CACTUS_SMALL else "CACTUS_LARGE"
                )
                y_pos = 105
                height = 35 if kind == KIND_CACTUS_SMALL else 50
                width = 25 if kind == KIND_CACTUS_SMALL else 50
            else:
                obstacle_type = "PTERODACTYL"
                y_pos = {
                    KIND_PTERO_HIGH: 50,
                    KIND_PTERO_MID: 75,
                    KIND_PTERO_LOW: 100,
                }[kind]
                height = 40
                width = 46
            observation["obstacle"] = {
                "type": obstacle_type,
                "yPos": y_pos,
                "width": width,
                "height": height,
                "gap": frames_to_impact * 9.0,
            }

            state = build_state(observation)
            mask = action_mask(observation)
            with torch.no_grad():
                logits = agent.net(torch.from_numpy(state).unsqueeze(0))
            logits = logits.squeeze(0).numpy()
            logits = np.where(mask > 0, logits, -np.inf)
            action = int(np.argmax(logits))
            votes[action] = votes.get(action, 0) + 1

        summary = ", ".join(
            f"{ACTION_NAMES[action]} x{count}" for action, count in votes.items()
        )
        print(f"  {KIND_NAMES[kind]}: {summary}")


if __name__ == "__main__":
    main()
