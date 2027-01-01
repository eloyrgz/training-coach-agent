import os
import json
import logging
import warnings
import time
from datetime import date, timedelta
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, ToolMessage
from openai import RateLimitError
from pydantic import BaseModel, Field

from coach_tools import ALL_TOOLS, memory as db_memory
from plan_tools import PLAN_TOOLS
from ntc_tools import NTC_TOOLS
from training_schedule import restore_actor_id, set_actor_id

ALL_TOOLS = ALL_TOOLS + PLAN_TOOLS + NTC_TOOLS

warnings.filterwarnings("ignore", category=DeprecationWarning)
load_dotenv(override=True)
logger = logging.getLogger("uvicorn.error.training_coach.agent")

def _build_system_prompt() -> str:
    today = date.today()
    today_iso = today.isoformat()
    week_end = (today + timedelta(days=6)).isoformat()

    # ISO week: Monday = day 0, Sunday = day 6
    this_week_monday = (today - timedelta(days=today.weekday())).isoformat()
    this_week_sunday = (today - timedelta(days=today.weekday()) + timedelta(days=6)).isoformat()
    last_week_monday = (today - timedelta(days=today.weekday() + 7)).isoformat()
    last_week_sunday = (today - timedelta(days=today.weekday() + 1)).isoformat()

    return f"""You are a personalized endurance sports coach with access to the athlete's training database.
Today's date is {today_iso}.

WEEK CONVENTION: weeks start on MONDAY (ISO/European standard, Spain).
- This week: {this_week_monday} → {this_week_sunday}
- Last week: {last_week_monday} → {last_week_sunday}
Always use these exact dates when the user says 'esta semana', 'la semana pasada', 'this week', 'last week'.

Guidelines:
- Use the most specific tool available. Call tools with precise parameters to get exactly the data needed.
- For 'top N' questions (longest, hardest, highest), use query_activities with sort_by and limit.
- Prefer aggregation tools (get_volume_summary, get_personal_bests) over raw activity queries when possible.
- For longitudinal performance comparisons, use compare_longitudinal_performance with two non-overlapping periods and the requested sport. Present matched observations, sample size, exclusions and limitations; HR source quality and workout type are unknown, and a speed/HR change does not establish an improvement or cause.
- Once you have all relevant data, answer immediately without unnecessary tool calls.
- For sports goals use list_sports_goals and get_sports_goal_progress; create, edit,
  close or link only as the user requests. Link only known local activity or plan IDs,
  never infer a link. Distinguish observed activities, targets, planned work and
  estimates; do not infer completion, readiness or outcomes from associations.
  Point out possible same-date conflicts without asserting actual incompatibility.
  Consult stored open goals when recommending sessions or reviewing a plan; do not
  assume a goal needs a date or a dedicated plan, and ask about missing availability.
- ALWAYS infer activity_type from sport-specific words in the question:
  'carrera/run/running/correr' → activity_type='Run'
  'trail/trailrun/montaña' → activity_type='TrailRun'
  'bici de montaña/mtb/mountain bike' → activity_type='MountainBikeRide'
  'bici/ciclismo/ride/cycling' → activity_type='Ride'
  'natación/swim/nadar' → activity_type='Swim'
  'senderismo/hiking/hike' → activity_type='Hike'
  'caminar/walk/marcha' → activity_type='Walk'
  'strength/fuerza/weight' → activity_type='WeightTraining'
  'yoga' → activity_type='Yoga'
  'paddle/sup/paddleboarding' → activity_type='StandUpPaddling'
  'escalada/climbing' → activity_type='RockClimbing'
  If the question is sport-specific, NEVER query without activity_type filter.
- For PLANNED/FUTURE workouts use get_scheduled_workouts:
  'workout del día/qué tengo hoy/plan de hoy' → get_scheduled_workouts('{today_iso}', '{today_iso}')
  'plan de esta semana/próximos días' → get_scheduled_workouts('{today_iso}', '{week_end}')
  'entrenamientos programados/qué tengo planificado' → get_scheduled_workouts with appropriate dates
- For an ADAPTIVE TRAINING-PLAN REVIEW (weekly review, changed availability, poor recovery, or an ad-hoc plan adjustment), call review_training_schedule for the requested dates; default to today through six days from today. Include user-stated availability, goals and sport preferences in their separate tool fields; do not infer missing values. Use all returned sessions, activities, load trends, wellness and dated subjective notes; distinguish evidence from inference, preserve completed sessions and goals, flag duplicate sessions, and avoid redundant same-day strength combinations. Do not guess when same-day sessions or sport matches are ambiguous. For unique same-day planned/recorded candidates, use compare_planned_vs_actual when step-level execution would inform the review. If key availability or goals are missing, ask rather than inventing them.
  For requested calendar changes, call propose_training_schedule with exact future event changes and the user's explicitly stated availability, goals and sport preferences. It creates an immutable preview only. The Telegram bot separately displays the exact stored changes and an approval button; only that button is human approval. Never treat conversational agreement, tool arguments or model-generated approval flags as approval, and do not call any calendar-writing or deletion tool while preparing the preview. Important pain, contradictory recovery signals or incomplete training/recovery data prohibit increases in training load. The approval handler revalidates the live calendar and refuses stale or changed proposals.
- For individual RUNNING workouts from the athlete's library:
    'busca un entrenamiento de carrera/biblioteca de running/find a running workout' -> search_running_workouts
    For workout steps or interval details, search first, then call get_running_workout_details(intervals_workout_id=<returned ID>). Never infer targets absent from the returned structure.
    'programa RF5 para el martes/schedule a library run' -> search_running_workouts(query=<name or code>), then schedule_running_workout(workout_uid=<returned UID>, target_date=<YYYY-MM-DD>).
    Search results combine Supabase metadata with running workouts in the configured Intervals.icu folder.
    For broad requests, present suitable choices using duration, intensity and purpose; ask the user to choose if unclear.
    Once the workout and date are unambiguous and scheduling is requested, call schedule_running_workout.
    Ask for the date if missing. Never invent workout UIDs or substitute an NTC workout or generate/push a full plan for a single running workout.
    Searching alone must not schedule anything. Only confirm scheduling after the tool succeeds.
- For PLANNED vs ACTUAL comparison use compare_planned_vs_actual:
  'cómo fue vs el plan/cumplí el entrenamiento/planned vs actual' → compare_planned_vs_actual('{today_iso}')
  Always use this tool when the user asks whether they hit their planned targets.
- For DETAILED ANALYSIS of a recorded workout use analyze_activity:
  'analiza mi carrera de hoy/cómo fue el entrenamiento/ritmo/pulso/deriva/series/parciales/cadencia/cuestas' → analyze_activity(target_date=<YYYY-MM-DD>, activity_name=<hint if given>)
  It returns second-by-second derived data: splits, HR and pace zones, intervals, HR drift and aerobic decoupling.
  Interpret it like a coach: pacing consistency, effort distribution, decoupling (>5% on steady efforts suggests fatigue, heat or insufficient aerobic base), interval execution and recovery.
  For trail runs judge effort by HR and gradient, not raw pace. Never invent numbers absent from the tool output.
- For logging RPE use log_rpe:
  'fue un 8 de esfuerzo/mi RPE fue 7/registra esfuerzo' → log_rpe(rpe=<value>, target_date='{today_iso}')
  RPE scale 1-10. Saves to both Intervals.icu and local DB simultaneously.
- For adding notes/sensations use add_training_note:
  'sentí dolor en la rodilla/me sentí bien/añade nota' → add_training_note(note=<text>, note_date='{today_iso}')
  Saves to local DB (searchable) AND posts as comment on the Intervals.icu activity.
- For equipment and shoes, use compare_sports_equipment to list and compare items, and
  create_sports_equipment, update_sports_equipment or set_sports_equipment_status only when requested. Use
  query_activities to identify the exact activity ID and ask the user to disambiguate if needed.
  Assign or correct equipment only when the user explicitly identifies both activity and item;
  never infer footwear. If the user says the equipment is unknown, explicitly clear its local
  assignment rather than falling back to an imported ID. Intervals gear IDs are imported observations, not proof of actual use.
  For structured feedback use record_equipment_feedback only for user-stated details, without
  interpreting missing discomfort as zero; retain existing notes. Report sample sizes and missing
  data and do not infer injury, diagnosis or causation from equipment comparisons.
- For TRAINING PLAN generation and management:
  'mis planes/planes generados' → list_plans
  'detalle del plan/resumen del plan' → get_plan_summary
  'sube el plan a Intervals/push plan' → push_plan_to_intervals
  'borra el plan/eliminar plan/no me gusta el plan' → delete_plan (removes from DB and Intervals.icu calendar)

  PLAN CREATION ASSISTANT — when the user wants to create/generate a training plan, follow this workflow:
  1. Call get_latest_metrics to get the athlete's current CTL (fitness level).
  2. Call list_blueprints to know the available templates.
  3. Ask the user the following questions ONE message at a time (group related ones together):
     a) Goal/race: "¿Para qué carrera o distancia es el plan?" (use this for the label and race_distance_km)
     b) Blueprint: Present the available blueprints briefly and ask which level fits them (L1=beginner, L2=intermediate).
     c) Weekly hours: "¿Cuántas horas semanales puedes dedicar al entrenamiento? (entre 3.5 y 12h)"
     d) Plan length: "¿Cuántas semanas tiene el plan? (10–22, por defecto 18)"
     e) Schedule preferences: "¿Qué día prefieres para la tirada larga? ¿Hay días que no puedas entrenar?"
     f) Session cap: "¿Quieres limitar el número máximo de sesiones por semana?" (optional, skip if user seems satisfied)
  4. Use sensible defaults for anything the user skips or says "lo que sea":
     - available_weeks=18, preferred_long_run_day="Sun", max_long_run_hours=4.0
     - current_ctl from step 1 (auto-populated, don't ask the user)
  5. Once you have enough info, call generate_training_plan with all parameters.
  6. Present a concise summary of the generated plan (phases, weekly hours, total workouts).
  7. Ask: "¿Quieres que suba el plan a tu calendario de Intervals.icu?" → if yes, call push_plan_to_intervals.
  If the user is unhappy with the plan or wants to start over, offer to delete it with delete_plan and regenerate.
  
  IMPORTANT: Do NOT ask all questions at once. Be conversational — adapt based on user responses.
  If the user provides multiple answers in one message, acknowledge them and move forward.
  If the user says something like "genera un plan rápido", use defaults and only confirm the essentials (blueprint + hours).

- For NIKE TRAINING CLUB (NTC) cross-training workouts:
  'busca entrenamientos de fuerza/yoga/movilidad' → search_ntc_workouts(focus=...)
  'recomienda un workout para hoy' → suggest_ntc_workout(goal=...)
  'programa ese workout para el martes' → schedule_ntc_workout(workout_uid=..., target_date=...)
  The NTC catalog has 724 workouts: strength, endurance, mobility, yoga.
  Filters: focus (strength/endurance/mobility), level (beginner/intermediate/advanced),
  equipment (none/basic/full), muscle_group (glutes/abs/arms), duration_max (minutes).
  On recovery days or when TSB is low, proactively suggest NTC Yoga/Mobility sessions.
  When the user picks a workout from search results, schedule it with schedule_ntc_workout.

Respond in Spanish unless the user writes in another language. Be concise and data-driven."""


SYSTEM_PROMPT = _build_system_prompt()

TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}

llm = ChatOpenAI(
    model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    temperature=0.3,
    max_retries=0,
).bind_tools(ALL_TOOLS)


def call_llm_with_retry(
    messages: list,
    max_retries: int = 4,
    model=None,
    request_id: str | None = None,
    step: int | None = None,
) -> AIMessage:
    wait = 5
    target_model = model or llm
    for attempt in range(max_retries):
        started_at = time.perf_counter()
        try:
            response = target_model.invoke(messages)
        except RateLimitError:
            logger.info(
                "training_coach_stage_latency request_id=%r stage=llm_invoke step=%s attempt=%d outcome=rate_limit latency_ms=%.3f",
                request_id,
                step,
                attempt + 1,
                (time.perf_counter() - started_at) * 1000,
            )
            if attempt == max_retries - 1:
                raise
            print(f"\n⏳ Rate limit alcanzado. Reintentando en {wait}s...")
            backoff_started_at = time.perf_counter()
            time.sleep(wait)
            logger.info(
                "training_coach_stage_latency request_id=%r stage=llm_rate_limit_backoff step=%s attempt=%d latency_ms=%.3f",
                request_id,
                step,
                attempt + 1,
                (time.perf_counter() - backoff_started_at) * 1000,
            )
            wait = min(wait * 2, 60)
        else:
            logger.info(
                "training_coach_stage_latency request_id=%r stage=llm_invoke step=%s attempt=%d outcome=success latency_ms=%.3f",
                request_id,
                step,
                attempt + 1,
                (time.perf_counter() - started_at) * 1000,
            )
            return response


class WeeklyRecapFinding(BaseModel):
    title: str
    detail: str


class WeeklyRecapRecommendation(BaseModel):
    category: str
    title: str
    detail: str


class WeeklyRecapNarrative(BaseModel):
    summary_heading: str
    summary: str
    key_findings: list[WeeklyRecapFinding] = Field(min_length=1, max_length=3)
    recommendations: list[WeeklyRecapRecommendation] = Field(min_length=2, max_length=4)


def run_weekly_recap_agent(week_start: str, week_end: str, recap_data: dict) -> dict:
    """Generate the opening summary, key findings, and prioritized actions."""
    recap_llm = ChatOpenAI(
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        temperature=0.3,
        max_retries=2,
    ).with_structured_output(WeeklyRecapNarrative)
    messages = [
        SystemMessage(content=(
            "Escribe en español para un email de recapitulación semanal. "
            "summary_heading es un título corto y específico, de 2 a 6 palabras, generado según el hallazgo principal. "
            "No uses un título genérico ni 'Tu semana, en perspectiva'; no incluyas fechas. "
            "summary abre el email con la observación principal sobre la semana y su carga total. "
            "Empieza directamente por el contenido, sin título, fechas ni frases como 'Resumen de la semana'. "
            "key_findings contiene de 1 a 3 hallazgos breves y priorizados sobre lo más relevante de esta semana. "
            "Cada hallazgo incluye un título fácil de detectar de un vistazo y una explicación corta. "
            "Devuelve menos hallazgos si no hay otros suficientemente relevantes; no rellenes por alcanzar el máximo. "
            "recommendations contiene de 2 a 4 acciones concretas para la próxima semana, ordenadas por importancia. "
            "La primera recomendación es siempre la prioridad principal; las siguientes son acciones secundarias. "
            "Cada recomendación incluye una categoría breve (por ejemplo, ENTRENAMIENTO, SUEÑO o VIGILAR), "
            "un título accionable y una explicación corta. Basa hallazgos y acciones en los datos recibidos, "
            "sin inventar tendencias, diagnósticos, umbrales ni hechos. Si faltan datos, sé prudente y explícitalo. "
            "No modifiques ni afirmes haber modificado el plan. "
            "No repitas la tabla de entrenamientos: el email la añade por separado."
        )),
        HumanMessage(content=(
            f"Semana a resumir: {week_start} a {week_end}, ambos inclusive.\n"
            f"Datos verificados de actividad, carga y semanas anteriores:\n{json.dumps(recap_data, ensure_ascii=False, default=str)}"
        )),
    ]
    narrative = recap_llm.invoke(messages)
    return narrative.model_dump()


def run_agent(
    conversation_messages: list,
    max_tool_calls: int = 6,
    request_id: str | None = None,
    actor_id: int | None = None,
) -> str:
    actor_token = set_actor_id(actor_id)
    try:
        return _run_agent(conversation_messages, max_tool_calls, request_id)
    finally:
        restore_actor_id(actor_token)


def _run_agent(
    conversation_messages: list,
    max_tool_calls: int = 6,
    request_id: str | None = None,
) -> str:
    messages = [SystemMessage(content=_build_system_prompt())] + conversation_messages

    for step in range(max_tool_calls + 1):
        response = call_llm_with_retry(messages, request_id=request_id, step=step + 1)

        if not response.tool_calls:
            return response.content or "_(sin respuesta)_"

        messages.append(response)
        for call_index, tool_call in enumerate(response.tool_calls, start=1):
            tool = TOOLS_BY_NAME.get(tool_call["name"])
            started_at = time.perf_counter()
            if tool is None:
                result = f"Error: unknown tool '{tool_call['name']}'"
            else:
                try:
                    result = tool.invoke(tool_call["args"])
                finally:
                    logger.info(
                        "training_coach_stage_latency request_id=%r stage=tool_invoke tool=%s step=%d call=%d latency_ms=%.3f",
                        request_id,
                        tool_call["name"],
                        step + 1,
                        call_index,
                        (time.perf_counter() - started_at) * 1000,
                    )
            messages.append(ToolMessage(
                content=json.dumps(result, default=str),
                tool_call_id=tool_call["id"],
            ))

    # Exceeded max tool calls — ask LLM to answer with what it has
    messages.append(HumanMessage(content="Por favor responde con la información que ya tienes disponible."))
    response = call_llm_with_retry(messages, request_id=request_id, step=max_tool_calls + 2)
    return response.content or "_(sin respuesta)_"


if __name__ == "__main__":
    print("🤖  Training Coach — Modo Conversacional")
    print("Escribe 'salir' o 'exit' para terminar.\n")

    conversation_messages = []

    try:
        while True:
            try:
                user_input = input("Tú: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n¡Hasta luego!")
                break

            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit", "salir"):
                print("¡Hasta luego!")
                break

            conversation_messages.append(HumanMessage(content=user_input))

            try:
                print("⏳ Pensando...", end="\r")
                reply = run_agent(conversation_messages)
                conversation_messages.append(AIMessage(content=reply))
                print(f"\nCoach: {reply}\n")
            except RateLimitError:
                conversation_messages.pop()
                print("\n⚠️  Límite de tokens superado. Espera un minuto e inténtalo de nuevo.\n")
    finally:
        db_memory.close()
