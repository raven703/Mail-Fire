"""Safe worker diagnostics: no mail text, payload, locals or dynamic exception messages."""
import ast
from pathlib import Path
from traceback import extract_tb


def training_error(exc):
    frames = extract_tb(exc.__traceback__)
    stack = [(frame.filename, frame.lineno, frame.name) for frame in frames]
    kind = type(exc).__name__
    if kind == "TrainingWindowLimitError" and type(exc).__module__ == "app.ml_multitask_train":
        return str(exc)[:160], stack, True
    # Reveal only a literal string in the application raise statement itself,
    # never user data interpolated into an exception message.
    for frame in reversed(frames):
        path = Path(frame.filename)
        if path.parent.name not in {"app", "records", "pipeline"}:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or not node.lineno <= frame.lineno <= getattr(node, "end_lineno", node.lineno):
                continue
            call = node.exc
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == kind and len(call.args) == 1
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str) and call.args[0].value == str(exc)):
                deterministic = kind == "ValueError" and call.args[0].value in {
                    "Training corpus changed; queue a new training job",
                    "Исходная модель удалена или изменена; создайте новое задание",
                    "Training engine/queue mismatch",
                    "Устраните дубли с разной разметкой фрагментов.",
                    "Для новой двухголовой модели нужны размеченные фрагменты в train.",
                    "В train нет размеченных положительных фрагментов.",
                    "Span is unalignable or shares a subword with another span",
                    "Multi-task requires windows within model/tokenizer capacity",
                    "Multi-task requires a fast BERT tokenizer with two special tokens",
                    "Multi-task window exceeds model capacity",
                    "Несовместимая исходная модель.",
                    "Неверный движок.", "Недопустимый порог F1.",
                }
                return f"{kind}: {call.args[0].value}"[:160], stack, deterministic
    return kind, stack, False
