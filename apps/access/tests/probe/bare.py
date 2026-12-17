"""Views that bypass the mandatory base classes (architecture-test fodder)."""

from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from apps.accounts.models import JobRole

from .serializers import JobRoleSerializer


class BareAPIView(APIView):
    def get(self, request, company_id=None):
        return Response({"leak": True})


class BareViewSet(ModelViewSet):
    queryset = JobRole.objects.all()
    serializer_class = JobRoleSerializer
