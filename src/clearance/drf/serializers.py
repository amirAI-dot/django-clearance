"""
A serializer that shows a person only the fields they may read, and takes
only the values they may write::

    class LoanSerializer(ProtectedFieldsSerializerMixin, serializers.ModelSerializer):
        class Meta:
            model = Loan
            fields = ('id', 'amount', 'rate', 'status')

A protected field the person may not read is **left out** - the key is not in
the answer. One they may read but not write is **read only**. A value sent
for either, or a value a status action claims that they are not allowed, is
**refused**, naming the field - never silently dropped, so a client that
thinks it saved something is told it did not.

**A related row's fields are protected the same.** A serializer nested in this
one - written out, or made by ``depth`` - is given this mixin too, so a
payment does not show the credit score of its loan. And a value is refused
under whatever name the serializer gives its field: ``decision``, with
``source='status'``, is the status.

**A related row is one the person may view.** A field choosing a related row
- a loan for a payment - takes the rows of that model the person may view,
and the one the row holds already: any other is refused as if it were not
there, which is all somebody who may not see it should learn.

**What it saves stays among the rows the person reaches**: a row made outside
the scope ``create`` was given in, or edited out of the scope it was reached
in, is refused with a 403 and the write undone - whatever ``perform_create``
the view wrote, because ``create`` and ``update`` ask. So does every row of a
list sent at once (``many=True``), which is saved whole or not at all.

The person is the request's (``context['request'].user``), or
``context['user']`` for a serializer used outside a view. A serializer with
neither refuses to be built: one that forgot whose it is would show every
field to everybody.

``ScopedModelViewSet`` and ``ProtectedSerializerMixin`` put this on a view's
serializer themselves.
"""

from collections.abc import Mapping
from functools import cache
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Model, Q
from rest_framework import serializers

from clearance.actions import stored_values
from clearance.fields import protection_of, readable_fields, writable_fields
from clearance.protocols import User
from clearance.querysets import visible
from clearance.safety import access_fields
from clearance.writes import refused_writes, require_within_scope, write_action


class ProtectedFieldsSerializerMixin:
    """Leaves out, locks and refuses what the person may not read or write."""

    context: Mapping[str, Any]
    instance: Any

    @property
    def protected_for(self) -> User:
        """Whose serializer this is: the request's person, or ``context['user']``."""
        user = self.context.get('user') or getattr(self.context.get('request'), 'user', None)

        if user is None:
            raise ImproperlyConfigured(
                f'{type(self).__name__} cannot tell whose fields to show: give it the request, '
                f"or context={{'user': ...}}."
            )

        return user  # type: ignore[no-any-return]

    @property
    def protected_model(self) -> type[Model]:
        model = getattr(getattr(self, 'Meta', None), 'model', None)

        if model is None:
            raise ImproperlyConfigured(
                f'{type(self).__name__} protects the fields of a model: use it on a '
                f'ModelSerializer.'
            )

        return model  # type: ignore[no-any-return]

    def get_fields(self) -> dict[str, serializers.Field]:  # type: ignore[type-arg]
        fields: dict[str, serializers.Field] = super().get_fields()  # type: ignore[misc, type-arg]
        model, user = self.protected_model, self.protected_for
        protected = protection_of(user).fields(model)

        locked = access_fields(user, model)

        for name, field in fields.items():
            _protect_nested(field)
            self._offer_reachable_rows(name, field)

            if (field.source or name) in locked:
                # Somebody's access: shown, never written here - a value sent is refused.
                field.read_only, field.required = True, False

        if not protected:
            return fields

        readable, writable = readable_fields(user, model), writable_fields(user, model)

        for name, field in list(fields.items()):
            target = field.source or name

            if target not in protected:
                continue

            if target not in readable:
                del fields[name]
            elif target not in writable:
                field.read_only, field.required = True, False

        return fields

    def _offer_reachable_rows(self, name: str, field: Any) -> None:
        """
        Narrow the rows a related field takes to those of its model the person
        may view - and the one this row holds already, or a row whose loan they
        may not see could not be saved at all. The superuser takes every row.
        """
        relation = getattr(field, 'child_relation', field)
        rows = getattr(relation, 'queryset', None)
        user = self.protected_for

        if not isinstance(relation, serializers.RelatedField) or rows is None:
            return

        if getattr(user, 'is_superuser', False) and user.is_active:
            return

        offered = Q(pk__in=visible(rows.model._default_manager.all(), user, 'view').values('pk'))
        held = self.instance if isinstance(self.instance, Model) else None

        # Not yet bound: a field's source is its name unless it was given one.
        source = getattr(field, '_kwargs', {}).get('source') or name

        if held is not None and '.' not in source:
            now: Any = getattr(held, source, None)
            keys = now.values('pk') if hasattr(now, 'values') else [getattr(now, 'pk', now)]
            offered |= Q(pk__in=keys)

        narrowed: Any = relation
        narrowed.queryset = rows.filter(offered)

    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, Mapping):
            obj = self.instance if isinstance(self.instance, Model) else None
            refused = refused_writes(self.protected_for, self.protected_model, data, obj)

            if refused:
                raise serializers.ValidationError({name: [why] for name, why in refused.items()})

        validated = super().to_internal_value(data)  # type: ignore[misc]
        # Again by the names of the model's fields: a field may be sent under another.
        self._refuse(validated)
        return validated

    def build_nested_field(self, *args: Any, **kwargs: Any) -> Any:
        """A serializer ``depth`` makes for a related row protects that row's fields too."""
        field_class, field_kwargs = super().build_nested_field(*args, **kwargs)  # type: ignore[misc]
        return protected_serializer(field_class), field_kwargs

    def _refuse(self, validated: Mapping[str, Any]) -> None:
        obj = self.instance if isinstance(self.instance, Model) else None
        refused = refused_writes(self.protected_for, self.protected_model, validated, obj)

        if refused:
            named = {field.source: name for name, field in self.fields.items()}  # type: ignore[attr-defined]
            raise serializers.ValidationError(
                {named.get(source, source): [why] for source, why in refused.items()}
            )

    def create(self, validated_data: Any) -> Any:
        """The row made, refused and undone when it is outside the scope of ``create``."""
        with transaction.atomic():
            made = super().create(validated_data)  # type: ignore[misc]
            self._require_written_within_scope(made, creating=True)

        return made

    def update(self, instance: Any, validated_data: Any) -> Any:
        """
        The row changed, refused and undone when it is moved out of the rows
        reached - or given a value of a status action it may not take now.
        """
        before = stored_values(self.protected_for, instance)

        with transaction.atomic():
            saved = super().update(instance, validated_data)  # type: ignore[misc]
            self._require_written_within_scope(saved, creating=False, before=before)

        return saved

    def _require_written_within_scope(
        self, saved: Model, *, creating: bool, before: Mapping[str, Any] | None = None
    ) -> None:
        # Asked in create and update, not save: a list sent at once is saved by
        # its ListSerializer, which calls them for each row and never this save.
        action = write_action(self.context.get('view'), creating=creating)
        require_within_scope(self.protected_for, action, saved, before=before)

    @classmethod
    def many_init(cls, *args: Any, **kwargs: Any) -> Any:
        """A list of these, saved in one transaction: a row refused undoes the rows before it."""
        rows = super().many_init(*args, **kwargs)  # type: ignore[misc]
        list_class: Any = type(rows)
        rows.__class__ = _all_or_none(list_class)
        return rows


class AllOrNoneListSerializerMixin:
    """A ``ListSerializer`` that saves every row or none of them."""

    def save(self, **kwargs: Any) -> Any:
        with transaction.atomic():
            return super().save(**kwargs)  # type: ignore[misc]


@cache
def _all_or_none(list_class: type[Any]) -> type[Any]:
    return type(list_class.__name__, (AllOrNoneListSerializerMixin, list_class), {})


def _protect_nested(field: Any) -> None:
    """
    Give a serializer nested in a protected one the mixin too - in place: it
    is already built, and reads whose it is from the serializer it is in.
    """
    nested = field.child if isinstance(field, serializers.ListSerializer) else field

    if isinstance(nested, serializers.ModelSerializer) and not isinstance(
        nested, ProtectedFieldsSerializerMixin
    ):
        nested.__class__ = protected_serializer(type(nested))


@cache
def protected_serializer(serializer_class: type[Any]) -> type[Any]:
    """
    ``serializer_class`` with ``ProtectedFieldsSerializerMixin`` - made once
    per class. A serializer of no model is returned as it is: its writes are
    the permission class's to guard.
    """
    if issubclass(serializer_class, ProtectedFieldsSerializerMixin) or not issubclass(
        serializer_class, serializers.ModelSerializer
    ):
        return serializer_class

    metaclass: Any = type(serializer_class)
    protected: type[Any] = metaclass(
        serializer_class.__name__,
        (ProtectedFieldsSerializerMixin, serializer_class),
        {'__module__': serializer_class.__module__},
    )
    return protected
