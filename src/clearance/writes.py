"""
What a person may not write, out of the values they sent.

    refused_writes(user, Loan, {'amount': 5, 'status': 'approved'}, loan)
    # {'status': 'You may not set status to approved.'}

A protected field they may not write is refused whatever its value; a value a
status action claims is refused to whoever is not allowed the action, from
where the row stands. On the user model, the fields that make up somebody's
access - their bundles and permissions, the superuser's flag, the fields a
role is read from - are refused too: they change through ``AccessService``,
under its safety rules, never by writing the account. Keys that are not
fields of the model are left alone - they are the serializer's or the
form's to judge.

Every door that takes values from outside asks this - the API's permission
class and its serializers - so a value is refused the same way whichever
door it came through, and the refusal names the field.

**And what is written stays among the rows the person reaches.** A scope that
only narrowed what is read would let somebody given "their own" create a row
for anybody else, or move a row to where they could never have reached it.
So every door asks, once the row is saved and inside the same transaction::

    with transaction.atomic():
        payment = form.save()
        require_within_scope(request.user, 'create', payment)

A row outside the scope the action was given in is refused, and the
transaction it was written in is undone. So is a status value the person
was not allowed to set on the row as it is saved: asked before it exists, an
action is asked of no row, and its scope - "the records of others" - could
not be judged. Editing, pass what the row held before - ``before=stored_values(
user, row)``, read before saving - so the action is asked from there. The
library's views, serializers and admin pages ask by themselves; a view of
the project's own that saves by hand asks as above.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import router
from django.db.models import Model
from django.db.models.deletion import Collector
from django.utils.translation import gettext_lazy as _

from clearance.actions import (
    clean_value,
    refused_values,
    status_actions_of,
    writable_values,
)
from clearance.conf import clearance_settings
from clearance.fields import writable_fields
from clearance.permissions import DeclaredPermissions
from clearance.protocols import User
from clearance.querysets import ScopedQuerySet, visible
from clearance.registry import registry
from clearance.safety import access_fields, is_own_account, own_fields

#: The actions that only look: a write made by a view of one is an edit.
_READS = frozenset({'view', 'list'})


def refused_writes(
    user: User, model: type[Model], data: Mapping[str, Any], obj: Model | None = None
) -> dict[str, str]:
    """``{field: why}`` for every value in ``data`` ``user`` may not write to ``obj``."""
    # A relation is written under its column's name too - ``officer_id`` for ``officer``.
    names = {
        key: field.name
        for field in (*model._meta.fields, *model._meta.many_to_many)
        for key in (field.name, field.attname)
    }
    sent = {names[key]: value for key, value in data.items() if key in names}

    if not sent:
        return {}

    writable = writable_fields(user, model)
    status_fields = status_actions_of(user).fields(model)
    refused: dict[str, str] = {}
    # On their own account, a field a rule scope reads as the person's is their access;
    # on anybody's, their bundles, their permissions, the superuser's flag and their role.
    own = own_fields(user) if is_own_account(user, obj) else frozenset()
    locked = own | access_fields(user, model)

    for name, value in sent.items():
        if (name in locked and _changes(model, obj, name, value)) or name not in writable:
            refused[name] = str(_('You may not write %(field)s.') % {'field': name})
        elif name in status_fields:
            cleaned = clean_value(model, name, value)

            if cleaned not in writable_values(user, model, name, obj):
                refused[name] = str(
                    _('You may not set %(field)s to %(value)s.') % {'field': name, 'value': value}
                )

    return refused


def _changes(model: type[Model], obj: Model | None, name: str, value: object) -> bool:
    """
    Whether ``value`` is other than ``obj`` holds in ``name`` - or, for a row
    not saved yet, other than the field's default: sent back, it is no change.
    A many-to-many field is compared as the set of rows it holds.
    """
    field: Any = model._meta.get_field(name)
    saved = obj if obj is not None and obj.pk is not None else None

    try:
        if field.many_to_many:
            sent = {
                field.target_field.to_python(getattr(item, 'pk', item)) for item in _many(value)
            }
            held = set(getattr(saved, name).values_list('pk', flat=True)) if saved else set()
            return sent != held

        one = getattr(value, 'pk', value)
        one = field.target_field.to_python(one) if field.is_relation else field.to_python(one)
    except (ValidationError, TypeError, ValueError):
        return True  # not a value of the field at all: not what it holds

    return bool(one != (getattr(saved, field.attname) if saved else field.get_default()))


def _many(value: object) -> Iterable[object]:
    """The values sent for a many-to-many field: a list of them, one alone, or none."""
    if value is None:
        return ()
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        return (value,)
    return value


def require_within_scope(
    user: User, action: str, obj: Model, *, before: Mapping[str, Any] | None = None
) -> None:
    """
    ``PermissionDenied`` unless ``obj``, as it is saved now, is among the rows
    ``user`` reaches for ``action`` - and holds no value a status action
    claims that ``user`` may not write to it.

    Asked after the row is written and inside the transaction that wrote it,
    so the refusal undoes the write: a row made outside the scope ``create``
    was given in, or edited out of the scope ``edit`` was.

    The values are asked about the row as it now stands, which only now there
    is: an order made already *approved* by somebody who may approve orders,
    but never their own - or made their own and approved in one edit - is
    refused here. A row just made (``create``) is asked from the fields'
    defaults; an edited one from ``before``, what
    ``clearance.actions.stored_values`` read before the write, and not at all
    without it::

        before = stored_values(request.user, order)
        with transaction.atomic():
            form.save()
            require_within_scope(request.user, 'edit', order, before=before)
    """
    if not registry.policy_for(type(obj)).within_scope(user, action, obj):
        raise PermissionDenied

    if (action == 'create' or before is not None) and refused_values(
        user, obj, None if action == 'create' else before
    ):
        raise PermissionDenied


def write_action(view: object, *, creating: bool) -> str:
    """
    The action whose scope a row written by ``view`` must stay within:
    ``create`` for a new row; otherwise the view's own - ``approve`` for a view
    that approves - and ``edit`` for a view that names only how it reads.
    """
    if creating:
        return 'create'

    named = getattr(view, 'get_scope_action', None)
    action = named() if callable(named) else None
    return action if isinstance(action, str) and action not in _READS else 'edit'


def require_deletable(user: User, rows: Model | Iterable[Model]) -> None:
    """
    ``PermissionDenied`` unless deleting ``rows`` - a row, or several - takes
    only rows ``user`` may delete: those rows, and every row a cascade would
    take with them.

    Asked before the delete. A row deleted with another is deleted all the
    same, so somebody allowed to delete a loan but no payment would otherwise
    delete its payments. Every model a cascade reaches that has a ``delete``
    permission is asked for it, within its scope. What has none to ask - a
    table Django makes for a many-to-many field, the library's own tables -
    and what Django keeps for itself - its admin site's log, its sessions and
    content types - goes as Django sends it.
    """
    found = [rows] if isinstance(rows, Model) else list(rows)

    if not found:
        return

    collector = _EveryRow(using=router.db_for_write(type(found[0])))
    collector.collect(found)

    for model, instances in collector.data.items():
        if not _guarded(model):
            continue

        keys = {instance.pk for instance in instances}
        reached = visible(model._default_manager.all(), user, 'delete').filter(pk__in=keys)

        if reached.count() != len(keys):
            raise PermissionDenied


class _EveryRow(Collector):
    """
    Django's collector, gathering every row a delete takes - as its admin site
    does - rather than deleting some by a query it never reads.
    """

    def can_fast_delete(self, *args: Any, **kwargs: Any) -> bool:
        return False


#: The apps whose rows Django keeps for itself: nobody is given them, and they go with a row.
_DJANGOS_OWN = frozenset({'admin', 'contenttypes', 'sessions'})


def _guarded(model: type[Model]) -> bool:
    """
    Whether deleting ``model``'s rows is asked: it is scoped or declares its
    permissions, or it keeps Django's ``delete`` and is not Django's own.
    """
    meta = model._meta

    if isinstance(model._default_manager.all(), ScopedQuerySet) or isinstance(
        meta.permissions, DeclaredPermissions
    ):
        return True

    return (
        not meta.auto_created
        and 'delete' in meta.default_permissions
        and meta.app_label not in _DJANGOS_OWN | clearance_settings.cascade_unasked_apps()
    )
