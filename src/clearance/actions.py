"""
Actions beyond view, create, edit and delete - the two kinds there are.

**A status action writes values.** Approving an order sets its status to
*approved* or *rejected*; nothing else does. Declared in code
(``build_permissions(status_actions=...)``) or made in the database
(``AccessService.create_status_action``), it **claims** its values: only
somebody allowed the action - its permission, the row within its scope, and
the row's current value among its ``from`` - writes them. A value no action
claims is written by whoever may write the row; several actions may claim
one field::

    writable_values(user, Order, 'status', order)   # {'pending', 'cancelled'}

The other kind - an action that does something new, found in the code - is
``clearance.discovery``'s.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.db.models import Model
from django.utils.translation import gettext

from clearance.fields import ModelKey, model_key, writable_fields
from clearance.grants import KEPT_PREFIX
from clearance.models import StatusAction, StatusActionValue
from clearance.permissions import (
    DEFAULT_ACTIONS,
    declared_status_actions,
    is_action_name,
)
from clearance.protocols import User
from clearance.registry import registry

#: The actions every model has: never a status action, never found.
STANDARD_ACTIONS: Final = frozenset({*DEFAULT_ACTIONS, 'list'})

#: Where the status actions are kept on a user object once read.
_CACHE_ATTRIBUTE = f'{KEPT_PREFIX}status_actions'


# ---------------------------------------------------------------------- status actions


@dataclass(frozen=True)
class Transition:
    """One status action: the values of one field it claims, and where from."""

    model: type[Model]
    code: str
    field: str
    to: frozenset[Any]
    start: frozenset[Any]

    def starts_from(self, current: object) -> bool:
        """Whether it may write from ``current``: from anywhere when ``from`` is empty."""
        return not self.start or current in self.start


def values_of(model: type[Model], field: str) -> frozenset[Any] | None:
    """Every value ``model.field`` can hold - its choices, or yes and no - or ``None``."""
    found = model._meta.get_field(field)

    if isinstance(found, models.BooleanField):
        return frozenset({True, False})

    if getattr(found, 'choices', None):
        return frozenset(value for value, _ in found.flatchoices)  # type: ignore[union-attr]

    return None


def status_action_problems(
    model: type[Model], code: str, field: str, to: Sequence[object], start: Sequence[object]
) -> list[str]:
    """What is wrong with a status action, said in full - for a refusal and for E015."""
    problems = []

    if not is_action_name(code):
        problems.append(
            gettext('%(code)r is not an action: use lowercase words joined by underscores.')
            % {'code': code}
        )
    elif code in STANDARD_ACTIONS:
        problems.append(gettext('%(code)r is an action every model has already.') % {'code': code})

    try:
        every = values_of(model, field)
    except FieldDoesNotExist:
        return [
            *problems,
            gettext('%(model)s has no field %(field)r.')
            % {'model': model.__name__, 'field': field},
        ]

    if every is None:
        return [
            *problems,
            gettext('%(field)s has no choices, and is not yes or no.')
            % {'field': f'{model.__name__}.{field}'},
        ]

    if not to:
        problems.append(gettext('It writes no value.'))

    for value in (*to, *start):
        if clean_value(model, field, value) not in every:
            problems.append(
                gettext('%(value)r is not one of the values of %(field)s.')
                % {'value': value, 'field': f'{model.__name__}.{field}'}
            )

    return problems


def transition(
    model: type[Model], code: str, field: str, to: Iterable[object], start: Iterable[object]
) -> Transition:
    """A status action, its values in the field's own types."""
    return Transition(
        model,
        code,
        field,
        frozenset(clean_value(model, field, value) for value in to),
        frozenset(clean_value(model, field, value) for value in start),
    )


class StatusActions:
    """Every status action as it stands: declared in code, or made in the database."""

    def __init__(self, stored: Mapping[ModelKey, tuple[Transition, ...]]) -> None:
        self._stored = MappingProxyType(dict(stored))

    @classmethod
    def load(cls) -> 'StatusActions':
        """
        What the database holds, read in one query - of the values, each with its
        action: an action that writes no value has nothing to claim.
        """
        values: dict[StatusAction, dict[str, list[str]]] = {}

        for value in StatusActionValue.objects.select_related('action__content_type'):
            ends = values.setdefault(
                value.action, {StatusActionValue.TO: [], StatusActionValue.FROM: []}
            )
            ends[value.end].append(value.value)

        stored: dict[ModelKey, list[Transition]] = {}

        for row, ends in values.items():
            model = row.content_type.model_class()

            if model is None or _missing(model, row.field):
                continue  # nothing left to write - clearance_check lists it

            found = transition(
                model, row.code, row.field, ends[StatusActionValue.TO], ends[StatusActionValue.FROM]
            )
            stored.setdefault(model_key(model), []).append(found)

        return cls({key: tuple(found) for key, found in stored.items()})

    def of(self, model: type[Model]) -> tuple[Transition, ...]:
        declared = tuple(
            transition(model, code, spec['field'], spec['to'], spec['from'])
            for code, spec in declared_status_actions(model).items()
            if not _missing(model, spec['field'])
        )
        return (*declared, *self._stored.get(model_key(model), ()))

    def on(self, model: type[Model], field: str) -> tuple[Transition, ...]:
        return tuple(found for found in self.of(model) if found.field == field)

    def fields(self, model: type[Model]) -> frozenset[str]:
        """The fields of ``model`` some status action writes."""
        return frozenset(found.field for found in self.of(model))


def status_actions_of(user: object) -> StatusActions:
    """The status actions, read once for ``user``'s request and kept on them."""
    cached: StatusActions | None = getattr(user, _CACHE_ATTRIBUTE, None)

    if cached is None:
        cached = StatusActions.load()
        setattr(user, _CACHE_ATTRIBUTE, cached)

    return cached


def writable_values(
    user: User, model: type[Model], field: str, obj: Model | None = None
) -> frozenset[Any]:
    """
    The values of ``field`` ``user`` may write to ``obj`` - or to a new row.

    Nothing when they may not write the field; every value for the superuser.
    Otherwise every value no status action claims, the value the row holds
    already - keeping it is no change - and the values of every action
    claiming them that they are allowed, from where the row stands.
    """
    saved = obj if obj is not None and obj.pk is not None else None
    current = getattr(saved, field) if saved is not None else _default(model, field)
    return _writable(user, model, field, current, saved)


def stored_values(user: User, obj: Model) -> dict[str, Any] | None:
    """
    What the fields a status action writes hold for ``obj`` as stored now -
    read before a write, so what the write sets is asked about from where the
    row stood. ``None`` for a row that is not stored yet.
    """
    if obj.pk is None:
        return None

    fields = sorted(status_actions_of(user).fields(type(obj)))

    if not fields:
        return {}

    found: dict[str, Any] | None = type(obj)._base_manager.filter(pk=obj.pk).values(*fields).first()
    return found


def refused_values(user: User, obj: Model, before: Mapping[str, Any] | None = None) -> list[str]:
    """
    The fields of ``obj`` - a row just written, and saved - holding a value a
    status action claims that ``user`` was not allowed to write to it: from
    ``before``, what ``stored_values`` read before the write, or from the
    field's default for a row just made.

    Before the write, the values a person may set are asked about the row as
    it stood - or, for a new one, about no row at all. A write that changes
    what a hook looks at - the row's owner, the field its scope reads - with
    the value would be judged by the row it no longer is. So the row is asked
    about once more as it is saved: the action's scope, and a hook such as
    "never one's own", answer for the row as it now stands.
    """
    model = type(obj)
    refused = []

    for field in sorted(status_actions_of(user).fields(model)):
        start = before[field] if before is not None and field in before else _default(model, field)
        value = getattr(obj, field)

        if value != start and value not in _writable(user, model, field, start, obj):
            refused.append(field)

    return refused


def _writable(
    user: User, model: type[Model], field: str, current: object, subject: Model | None
) -> frozenset[Any]:
    """
    The values of ``field`` ``user`` may write to a row holding ``current`` -
    each action that claims one asked about ``subject``, or about no row.
    """
    every = values_of(model, field)

    if every is None:
        raise ValueError(f'{model.__name__}.{field} has no values to choose from.')

    if field not in writable_fields(user, model):
        return frozenset()

    transitions = status_actions_of(user).on(model, field)

    if not transitions or (getattr(user, 'is_superuser', False) and user.is_active):
        return every

    policy = registry.policy_for(model)
    claimed = frozenset().union(*(found.to for found in transitions))
    allowed = {
        code
        for code in dict.fromkeys(found.code for found in transitions)
        if policy.allows(user, code, subject)
    }
    given = frozenset().union(
        *(found.to for found in transitions if found.code in allowed and found.starts_from(current))
    )

    return (every - claimed) | given | (every & {current})


#: Yes and no, as a form and an API send them - the words DRF's own ``BooleanField`` takes.
_YES: Final = frozenset({'true', 't', 'yes', 'y', 'on', '1'})
_NO: Final = frozenset({'false', 'f', 'no', 'n', 'off', '0'})


def clean_value(model: type[Model], field: str, value: object) -> object:
    """
    ``value`` as the field holds it - ``'1'`` is ``1`` for a number, and
    ``'on'`` is yes for a yes or no - or as it was.
    """
    found: Any = model._meta.get_field(field)

    if isinstance(found, models.BooleanField) and isinstance(value, str):
        word = value.strip().lower()
        value = True if word in _YES else False if word in _NO else value

    try:
        return found.to_python(value)
    except ValidationError:
        return value


def _default(model: type[Model], field: str) -> object:
    return model._meta.get_field(field).get_default()  # type: ignore[union-attr]


def _missing(model: type[Model], field: str) -> bool:
    try:
        return values_of(model, field) is None
    except FieldDoesNotExist:
        return True
