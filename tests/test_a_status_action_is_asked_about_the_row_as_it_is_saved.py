"""
A status action's values are allowed for the row as it is saved, not as it was.

Before a write, the values a person may set were asked about the row as it
stood - or, for a new one, about no row at all. So a hook looking at the row
never saw the one written: somebody who may approve loans, but never their
own, made one of their own already approved, or made somebody's theirs and
approved it in one edit; and a loan made approved was never asked whether it
was within the scope the approval was given in. If these fail, a door judges
a status by a row that is not the one saved.
"""

from typing import Any

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory
from django.views.generic import CreateView, UpdateView
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from clearance.actions import refused_values, stored_values
from clearance.drf.viewsets import ScopedModelViewSet
from clearance.views import PolicyRequiredMixin, ProtectedFieldsViewMixin, ScopedQuerySetMixin
from clearance.writes import require_within_scope
from tests.conftest import MakeUser
from tests.project.accounts.models import Person
from tests.project.lending.models import Loan
from tests.project.lending.policies import loan_access

pytestmark = pytest.mark.django_db

#: May look at every loan and every person, and approve any loan - but, by
#: ``LoanPolicy``, never their own.
APPROVER = (
    ('lending.loan_view', 'all'),
    ('lending.loan_approve', 'all'),
    ('accounts.view_person', 'all'),
)


class OpenLoanSerializer(serializers.ModelSerializer):  # type: ignore[type-arg]
    """A loan whose applicant is written too - as a desk taking applications writes it."""

    class Meta:
        model = Loan
        fields = ('id', 'applicant', 'amount', 'status')


class OpenLoans(ScopedModelViewSet):
    queryset = Loan.objects.all()
    serializer_class = OpenLoanSerializer


def send(actor: Person, method: str, loan: Loan | None, data: dict[str, Any]) -> Response:
    request = getattr(APIRequestFactory(), method)('/', data, format='json')
    force_authenticate(request, user=actor)
    actions = {'post': 'create', 'patch': 'partial_update'}
    view = OpenLoans.as_view({method: actions[method]})
    response: Response = view(request) if loan is None else view(request, pk=loan.pk)
    return response


def fresh(loan: Loan) -> Loan:
    return Loan.objects.get(pk=loan.pk)


# ---------------------------------------------------------------------- the API


def test_a_loan_of_ones_own_is_not_made_already_approved(make_user: MakeUser) -> None:
    """The project's own viewset makes every loan the applicant's: approving it is refused."""
    from tests.project.lending.api import LoanViewSet

    clerk = make_user(*APPROVER, ('lending.loan_create', 'own'))
    request = APIRequestFactory().post('/', {'amount': 7, 'status': 'approved'}, format='json')
    force_authenticate(request, user=clerk)

    response = LoanViewSet.as_view({'post': 'create'})(request)

    assert response.status_code == 403
    assert not Loan.objects.exists()


def test_a_loan_made_approved_is_within_the_scope_the_approval_was_given_in(
    make_user: MakeUser,
) -> None:
    """Approving only the loans they review, nobody makes one approved that they do not."""
    officer = make_user(
        ('lending.loan_view', 'all'),
        ('lending.loan_create', 'all'),
        ('lending.loan_approve', 'reviewing'),
        ('accounts.view_person', 'all'),
    )
    applicant = make_user()

    made = send(
        officer, 'post', None, {'applicant': applicant.pk, 'amount': 7, 'status': 'approved'}
    )

    assert made.status_code == 403
    assert not Loan.objects.exists()


def test_a_loan_of_somebody_elses_is_made_approved_by_whoever_may_approve_it(
    make_user: MakeUser,
) -> None:
    officer = make_user(*APPROVER, ('lending.loan_create', 'all'))
    applicant = make_user()

    made = send(
        officer, 'post', None, {'applicant': applicant.pk, 'amount': 7, 'status': 'approved'}
    )
    pending = send(
        make_user(('lending.loan_create', 'all'), ('accounts.view_person', 'all')),
        'post',
        None,
        {'applicant': applicant.pk, 'amount': 7},
    )

    assert made.status_code == 201
    assert Loan.objects.get(pk=made.data['id']).status == 'approved'
    assert pending.status_code == 201  # the default needs no action at all


def test_a_loan_is_not_made_ones_own_and_approved_in_one_edit(make_user: MakeUser) -> None:
    officer = make_user(*APPROVER, ('lending.loan_edit', 'all'))
    applicant = make_user()
    loan = Loan.objects.create(applicant=applicant, amount=5)

    taken = send(officer, 'patch', loan, {'status': 'approved', 'applicant': officer.pk})

    assert taken.status_code == 403
    assert (fresh(loan).applicant, fresh(loan).status) == (applicant, 'pending')

    # Approving it as it is - somebody else's - is the approval it was given for.
    assert send(officer, 'patch', loan, {'status': 'approved'}).status_code == 200
    # And once approved, changing what else it holds asks nothing of the approval.
    assert send(officer, 'patch', loan, {'amount': 9}).status_code == 200


# ---------------------------------------------------------------------- Django's views


class LoanDeskView(  # type: ignore[misc]
    ProtectedFieldsViewMixin, PolicyRequiredMixin, ScopedQuerySetMixin, UpdateView
):
    policy = loan_access.policy
    queryset = Loan.objects.all()
    fields = ('applicant', 'amount', 'status')
    success_url = '/loans/'


class LoanApplicationView(  # type: ignore[misc]
    ProtectedFieldsViewMixin, PolicyRequiredMixin, ScopedQuerySetMixin, CreateView
):
    policy = loan_access.policy
    queryset = Loan.objects.all()
    fields = ('applicant', 'amount', 'status')
    success_url = '/loans/'


def post(view: Any, actor: Person, data: dict[str, Any], **kwargs: Any) -> Any:
    request = RequestFactory().post('/', data)
    request.user = actor
    return view.as_view()(request, **kwargs)


def test_a_django_view_asks_about_the_row_it_saves(make_user: MakeUser) -> None:
    officer = make_user(*APPROVER, ('lending.loan_edit', 'all'), ('lending.loan_create', 'all'))
    applicant = make_user()
    loan = Loan.objects.create(applicant=applicant, amount=5)
    theirs = {'applicant': officer.pk, 'amount': 5, 'status': 'approved'}

    with pytest.raises(PermissionDenied):
        post(LoanDeskView, officer, theirs, pk=loan.pk)

    with pytest.raises(PermissionDenied):
        post(LoanApplicationView, officer, theirs)

    assert (fresh(loan).applicant, fresh(loan).status) == (applicant, 'pending')
    assert list(Loan.objects.all()) == [loan]

    approved = {'applicant': applicant.pk, 'amount': 5, 'status': 'approved'}
    assert post(LoanDeskView, officer, approved, pk=loan.pk).status_code == 302
    assert fresh(loan).status == 'approved'


# ---------------------------------------------------------------------- the admin site


def admin_of(person: Person) -> Client:
    Person.objects.filter(pk=person.pk).update(is_staff=True)
    client = Client()
    client.force_login(person)
    return client


def test_the_admin_site_asks_about_the_row_it_saves(make_user: MakeUser) -> None:
    officer = make_user(*APPROVER, ('lending.loan_edit', 'all'), ('lending.loan_create', 'all'))
    applicant = make_user()
    loan = Loan.objects.create(applicant=applicant, amount=5)
    client = admin_of(officer)
    theirs = {
        'applicant': officer.pk,
        'amount': '5',
        'region': '',
        'status': 'approved',
        'payments-TOTAL_FORMS': '0',
        'payments-INITIAL_FORMS': '0',
    }

    changed = client.post(f'/admin/lending/loan/{loan.pk}/change/', theirs)
    added = client.post('/admin/lending/loan/add/', theirs)

    assert (changed.status_code, added.status_code) == (403, 403)
    assert (fresh(loan).applicant, fresh(loan).status) == (applicant, 'pending')
    assert list(Loan.objects.all()) == [loan]

    approved = {**theirs, 'applicant': applicant.pk}
    assert client.post(f'/admin/lending/loan/{loan.pk}/change/', approved).status_code == 302
    assert fresh(loan).status == 'approved'


# ---------------------------------------------------------------------- by hand


def test_a_view_of_the_projects_own_asks_from_what_it_read_before_the_write(
    make_user: MakeUser,
) -> None:
    officer = make_user(*APPROVER, ('lending.loan_edit', 'all'))
    loan = Loan.objects.create(applicant=make_user(), amount=5)

    assert stored_values(officer, Loan(applicant=officer, amount=1)) is None  # not stored yet
    before = stored_values(officer, loan)
    assert before == {'status': 'pending'}

    loan.applicant, loan.status = officer, 'approved'
    loan.save()

    assert refused_values(officer, loan, before) == ['status']
    with pytest.raises(PermissionDenied):
        require_within_scope(officer, 'edit', loan, before=before)

    # Without what it read before, an edit is asked about its scope alone, as it was.
    require_within_scope(officer, 'edit', loan)
