# Этот файл отвечает за экран приложения. Обращения к OpenAI и PlantUML описаны в uml.py.
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import streamlit as st

from plantuml_local import LocalPlantUML
from uml import MODELS, OpenAI, PlantUML, Result, Settings, generate, password_matches, read_env

# Ищем настройки и файл .env в той же папке, где лежит app.py. Папка, из которой запустили команду,
# может быть другой.
ROOT = Path(__file__).resolve().parent


# Хранит текущее фоновое задание вкладки и сигнал, которым пользователь может его отменить.
@dataclass(frozen=True)
class PendingGeneration:
    future: Future[Result]
    cancelled: Event


# Создаёт общий набор рабочих потоков. Они ждут ответов сервисов, пока страница принимает нажатия.
@st.cache_resource
def generation_workers() -> ThreadPoolExecutor:
    return ThreadPoolExecutor()


# Хранит один сервер PicoWeb для всех вкладок, чтобы он не запускался заново при каждом действии.
@st.cache_resource
def managed_renderer(url: str, timeout: float) -> LocalPlantUML:
    return LocalPlantUML(url, timeout, ROOT / "plantuml.jar")


# Обновляет только статус обработки. При завершении или отмене обновляет всю страницу.
@st.fragment(run_every=0.25)
def generation_status() -> None:
    pending = st.session_state.get("pending_generation")
    # Если задания уже нет, убирать или показывать в этом блоке нечего.
    if pending is None:
        return
    st.caption("Обработка запроса…")
    # Останавливаем задание, если оно ждёт запуска. Если оно уже началось, оно увидит сигнал
    # отмены между этапами. В обоих случаях убираем его из текущей вкладки.
    if st.button("Отмена", key="cancel_generation"):
        pending.cancelled.set()
        pending.future.cancel()
        st.session_state.pop("pending_generation")
        st.session_state.generation_cancelled = True
        st.session_state.sync_editor = True
        st.rerun()
    # Забираем ответ только у задания, которое ещё активно в этой вкладке.
    if pending.future.done():
        st.session_state.pop("pending_generation")
        st.session_state.result = pending.future.result()
        st.session_state.sync_editor = True
        st.rerun()


# Проверяет право на вход и останавливает показ остальной страницы, пока пользователь не
# авторизован.
def authenticate(password: str) -> None:
    # Если в этой вкладке уже вошли, пропускаем форму входа и продолжаем открывать страницу.
    if st.session_state.get("authenticated"):
        return
    # Если пароль в настройках отсутствует, сообщаем об этом и закрываем доступ к форме запроса.
    if not password:
        st.error("Укажите APP_PASSWORD в файле .env.")
        st.stop()
    # Форма передаёт введённый пароль приложению, когда пользователь нажимает «Войти». Поле скрывает
    # символы и обозначено как ввод существующего пароля.
    with st.form("login"):
        supplied = st.text_input("Пароль", type="password", autocomplete="current-password")
        submitted = st.form_submit_button("Войти")
    # Проверяем пароль только после того, как пользователь отправил форму.
    if submitted:
        # Если пароль верный, запоминаем вход для этой вкладки и обновляем страницу, чтобы сразу
        # показать форму запроса.
        if password_matches(password, supplied):
            st.session_state.authenticated = True
            st.rerun()
        st.error("Неверный пароль")
    # До успешного входа Streamlit останавливает выполнение страницы на этом месте.
    st.stop()


# Отмечает, что пользователь изменил код. Основная функция увидит отметку при следующем обновлении
# страницы.
def mark_editor_change() -> None:
    st.session_state.editor_changed = True


# Позволяет выбрать, какой файл скачать. Закрытие окна не меняет запрос и результат во вкладке.
@st.dialog("Сохранить результат")
def save_result(result: Result) -> None:
    choice = st.radio("Что вы хотите сохранить?", ("Диаграмму (.png)", "Код PlantUML (.puml)"), index=0)
    # Для диаграммы отдаём полученный PNG. Для кода создаём текстовый файл в кодировке UTF-8.
    if choice == "Диаграмму (.png)":
        data, filename, mime = result.image, "diagram.png", "image/png"
        # При ошибке визуализации пользователь всё равно может выбрать и скачать исходный код.
        if data is None:
            st.info("Изображение недоступно. Выберите код PlantUML, чтобы сохранить его.")
    else:
        data = result.code.encode("utf-8") if result.code is not None else None
        filename, mime = "diagram.puml", "text/plain; charset=utf-8"

    confirm, cancel = st.columns(2)
    downloaded = confirm.download_button(
        "Подтвердить", data=data or b"", file_name=filename, mime=mime,
        type="primary", disabled=data is None,
    )
    # Прижимаем отмену к правому краю нижней строки.
    with cancel.container(horizontal=True, horizontal_alignment="right"):
        cancelled = st.button("Отмена", key="cancel_save_dialog")
    # После скачивания или отмены обновляем страницу, чтобы закрыть окно.
    if downloaded or cancelled:
        st.rerun()


# Выводит то, что удалось получить после запроса или правки кода.
def display_result(result: Result, *, pending: bool) -> None:
    # Если произошла ошибка, показываем её под полем запроса, перед остальной частью результата.
    if result.error:
        st.error(result.error)
    # Для каждого исправления выводим отдельную строку с местом правки и её причиной.
    for correction in result.corrections:
        st.text(f"Исправление в исходном коде, строка {correction.line}. {correction.message}")
    # Если результат не содержит кода, редактор, изображение и описание не выводятся.
    if result.code is None:
        return

    # Здесь можно изменить PlantUML. Выход из поля или Ctrl+Enter передаёт изменённый текст
    # приложению.
    st.text_area("Код PlantUML", value=None, key="plantuml_editor", height=270, on_change=mark_editor_change,
                 disabled=pending,
                 help="Чтобы применить правки, выйдите из поля или нажмите Ctrl+Enter.")
    # Показываем изображение, только если сервер вернул его успешно.
    if result.image is not None:
        st.image(result.image)
    # Если OpenAI вернул описание, показываем название типа диаграммы и её содержание.
    if result.analysis is not None:
        st.subheader(f"Описание · {result.analysis.diagram_type}")
        # Нумеруем пункты с единицы и выводим их в том порядке, который вернула модель.
        for index, step in enumerate(result.analysis.steps, 1):
            st.text(f"{index}. {step}")
        # Добавляем раздел допущений, только если модель указала хотя бы одно.
        if result.analysis.assumptions:
            st.subheader("Допущения")
            # Выводим каждое допущение отдельным пунктом.
            for assumption in result.analysis.assumptions:
                st.text(f"• {assumption}")


# Собирает страницу, выбирает действие пользователя и показывает последний результат текущей
# вкладки.
def main() -> None:
    st.set_page_config(page_title="Генератор UML", layout="centered")
    # Эти правила оформления делают рамку активного поля серой. Поля, помеченные как ошибочные,
    # исключены из правила.
    st.html("""
        <style>
        :is(
            [data-testid="stTextInputRootElement"],
            [data-testid="stTextAreaRootElement"],
            [data-baseweb="input"],
            [data-baseweb="textarea"],
            [data-baseweb="select"] > div,
            [data-testid="stSelectbox"] div:has(> input[role="combobox"])
        ):focus-within:not(:has([aria-invalid="true"])) {
            border-color: #808080;
        }
        </style>
    """)
    st.title("Генератор UML")
    # Сначала читаем пароль из .env и проверяем вход. Форма запроса появляется только после этой
    # проверки.
    env = read_env(ROOT / ".env")
    try:
        env.update(dict(st.secrets))
    except FileNotFoundError:
        pass
    authenticate(env.get("APP_PASSWORD", ""))
    # Пробуем прочитать обычные настройки приложения из config.json.
    try:
        settings = Settings.load(ROOT / "config.json")
    # Если настройки не удалось прочитать или их значения некорректны, показываем сообщение и
    # останавливаем загрузку страницы.
    except (OSError, ValueError, TypeError):
        st.error("Проверьте настройки в файле config.json.")
        st.stop()
    # Готовим два обращения к сервисам. Ключ OpenAI берём из .env, а адрес PlantUML и время ожидания
    # берём из настроек.
    ai = OpenAI(env.get("OPENAI_API_KEY", ""), settings.openai_timeout_seconds)
    # Облачная копия запускает свой сервер. При внешнем сервере используем указанный адрес напрямую.
    if settings.plantuml_managed:
        renderer = managed_renderer(settings.plantuml_url, settings.plantuml_timeout_seconds)
    else:
        renderer = PlantUML(settings.plantuml_url, settings.plantuml_timeout_seconds)

    # Каталог моделей и значение по умолчанию определяют содержимое выпадающего списка.
    model = st.selectbox("Модель", MODELS, index=MODELS.index(settings.default_model))
    temperature_supported = model == "gpt-4o-mini"
    temperature = st.slider(
        "Температура", 0.0, 1.0, float(settings.default_temperature), 0.05,
        key="temperature", disabled=not temperature_supported,
    )
    # Если выбранная модель не принимает температуру, объясняем, почему ползунок отключён.
    if not temperature_supported:
        st.caption("gpt-5-mini не поддерживает настройку температуры.")
    pending = "pending_generation" in st.session_state
    result = st.session_state.get("result")
    can_save = not pending and result is not None and result.code is not None
    # Текст запроса можно дописывать во время обработки. Повторную отправку включаем после завершения
    # или отмены текущего запроса.
    with st.form("generate"):
        query = st.text_area("Запрос", height=160,
                             placeholder="Опишите процесс, укажите тип диаграммы или вставьте PlantUML")
        with st.container(horizontal=True):
            submitted = st.form_submit_button("Построить диаграмму", disabled=pending)
            save_requested = st.form_submit_button("Сохранить результат", disabled=not can_save)

    # Забираем отметку о правке редактора и сразу удаляем её, чтобы та же правка не отправилась
    # повторно.
    edited = st.session_state.pop("editor_changed", False)
    # Начинаем обработку после отправки запроса или правки кода, если вкладка ещё не ждёт ответа.
    if not pending and (submitted or edited):
        st.session_state.generation_cancelled = False
        # Если отправили пустой запрос или одни пробелы, показываем сообщение и пропускаем вызовы
        # сервисов.
        if submitted and not query.strip():
            st.session_state.result = Result(error="Введите запрос или вставьте код PlantUML.")
            st.session_state.sync_editor = True
        # В остальных случаях определяем, откуда взять текст. Если нажата кнопка построения,
        # используем текст из формы.
        else:
            from_editor = not submitted
            text = st.session_state.plantuml_editor if from_editor else query
            cancelled = Event()
            future = generation_workers().submit(
                generate, text, model, temperature, ai, renderer,
                from_editor=from_editor, cancelled=cancelled,
            )
            st.session_state.pending_generation = PendingGeneration(future, cancelled)
            st.rerun()

    # Кнопка сохранения открывает окно для готового результата без нового запроса к сервисам.
    if save_requested and can_save:
        save_result(result)

    # Пока идёт обработка, показываем статус и кнопку отмены под полем запроса.
    if pending:
        generation_status()
    # Подтверждаем отмену, пока пользователь не отправит следующий запрос.
    if st.session_state.get("generation_cancelled"):
        st.info("Обработка отменена.")

    result = st.session_state.get("result")
    # Обновляем редактор до его вывода. При отмене здесь остаётся последний полученный результат.
    if st.session_state.pop("sync_editor", False):
        # Подставляем код результата, если он есть.
        if result is not None and result.code is not None:
            st.session_state.plantuml_editor = result.code
        # Если доступного кода нет, очищаем редактор.
        else:
            st.session_state.pop("plantuml_editor", None)

    # Если в этой вкладке уже есть результат, выводим его под формой запроса.
    if result is not None:
        display_result(result, pending=pending)


# Запускаем страницу, когда этот файл открыт как приложение.
if __name__ == "__main__":
    main()
