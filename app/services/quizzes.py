"""Question validation, grading and feedback shared by quiz creation and review."""

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Question(BaseModel):
    """Public version of a question, with no correct answer or hints."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=600)
    options: list[Annotated[str, Field(min_length=1, max_length=400)]] = Field(
        min_length=2, max_length=5
    )


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split()).rstrip(".!?")


class QuizQuestion(Question):
    correct_index: int = Field(strict=True, ge=0, le=4)
    explanation: str = Field(min_length=1, max_length=1200)
    recommendation: str = Field(min_length=1, max_length=600)

    @model_validator(mode="after")
    def validate_options(self) -> Self:
        if self.correct_index >= len(self.options):
            raise ValueError("Answer is outside the list of options")
        if len({_normalized(option) for option in self.options}) != len(self.options):
            raise ValueError("Options must be distinct")
        # PostgreSQL JSONB cannot store null characters, even escaped ones.
        if any(
            "\0" in text
            for text in (self.question, *self.options, self.explanation, self.recommendation)
        ):
            raise ValueError("Invalid character in quiz")
        return self


class ReviewedQuestion(QuizQuestion):
    selected_index: int


class QuizContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: list[QuizQuestion] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_questions(self) -> Self:
        if len({_normalized(q.question) for q in self.questions}) != len(self.questions):
            raise ValueError("Questions must be distinct")
        return self

    def grade(self, answers: list[int]) -> tuple[int, int]:
        total = len(self.questions)
        if len(answers) != total:
            raise ValueError("Answer every question")
        correct = 0
        for question, selected in zip(self.questions, answers, strict=True):
            if not 0 <= selected < len(question.options):
                raise ValueError("Select an existing answer")
            correct += selected == question.correct_index
        # Round halves upwards, matching Math.round in the web client.
        return correct, (correct * 100 + total // 2) // total

    def review(self, answers: list[int]) -> list[ReviewedQuestion]:
        return [
            ReviewedQuestion(**question.model_dump(), selected_index=selected)
            for question, selected in zip(self.questions, answers, strict=True)
        ]
