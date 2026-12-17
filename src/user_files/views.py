from typing import Optional
from chunked_upload.models import ChunkedUpload
from chunked_upload.views import ChunkedUploadCompleteView, ChunkedUploadView
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.files.uploadedfile import UploadedFile
from django.db.models import Q, Count, QuerySet
from django.http import HttpRequest, HttpResponse, Http404
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
import pandas as pd
from rest_framework import generics, permissions, filters
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.views import APIView
from common.pagination import StandardResultsSetPagination
from common.access_control import can_edit_user_file, can_view_user_file, user_file_visibility_q
from institutions.models import Institution
from institutions.serializers import InstitutionSimpleSerializer
from user_files.serializers import UserFileSerializer, UserFileWithoutFileObjSerializer
from .models import UserFile
from rest_framework.response import Response
from rest_framework import status


class UserFileChunkedUploadView(ChunkedUploadView):
    """API to upload a chunk of a user file"""
    model = ChunkedUpload
    field_name = 'file_obj'


class UserFileChunkedUploadCompleteView(ChunkedUploadCompleteView):
    """API to complete the upload"""
    model = ChunkedUpload
    do_md5_check = True
    raised_exception: Optional[ValidationError] = None  # To use in the get_response_data

    def on_completion(self, uploaded_file: UploadedFile, request):
        """Callback when the upload is complete"""
        data = request.POST.dict()
        data['file_obj'] = uploaded_file  # Assigns the uploaded file to the new object
        serializer = UserFileSerializer(data=data, context={'request': request})
        try:
            serializer.is_valid(raise_exception=True)  # is_valid() must be called
            serializer.save()
        except ValidationError as ex:
            self.raised_exception = ex

    def get_response_data(self, chunked_upload: ChunkedUpload, request):
        """Final response, returns the created UserFile object"""
        if self.raised_exception is None:
            return {'ok': True}

        error_msg = self.raised_exception.detail['file_obj']['status']['message']
        return {
            'ok': False,
            'file': None,
            'errorMsg': error_msg
        }


def get_an_user_file(user: AbstractBaseUser, user_file_pk: int) -> UserFile:
    """
    Returns the specific User's file object from DB
    @param user: User to retrieve his Dataset
    @param user_file_pk: ID of the UserFile to retrieve
    @raise 404 HTTP error if the object isn't in the DB
    @return: UserFile object
    """
    queryset = get_user_files(
        user,
        public_only=False,
        private_only=False,
        with_survival_only=False
    )
    return get_object_or_404(queryset, pk=user_file_pk)


def get_own_user_files(user: AbstractBaseUser):
    """
    Returns only the User's Files which were uploaded by himself.
    @param user: User to retrieve his Datasets
    @return: User's Files
    """
    return UserFile.objects.filter(user=user)


def get_user_files(user: AbstractBaseUser, public_only: bool, private_only: bool, with_survival_only: bool) -> QuerySet:
    """
    Returns the User's files objects from DB
    @param user: User to retrieve his Datasets
    @param public_only: If True retrieves only the public Datasets
    @param private_only: If True retrieves only the uploaded Datasets by the User, otherwise, returns all public
    datasets and the Datasets of the Institutions the user belongs to. If public_only is set to True, this parameter
    is ignored
    @param with_survival_only: If True retrieves only the clinical Datasets which have at least on survival column tuple
    @return: QuerySet of UserFile objects
    """
    if public_only:
        # Gets public Datasets
        filter_condition = Q(is_public=True)
    elif private_only:
        # Gets UserFiles which belong to the current user
        filter_condition = Q(user=user)
    else:
        # Gets public and institution datasets too
        filter_condition = user_file_visibility_q(user)

    # Filters by survival data
    user_files_objects = UserFile.objects
    if with_survival_only:
        user_files_objects = user_files_objects.annotate(survival_columns_count=Count('survival_columns'))
        filter_condition &= Q(survival_columns_count__gt=0)

    return user_files_objects.filter(filter_condition).select_related('tag').distinct()


class UserFileHeaders(APIView):
    permission_classes = [permissions.IsAuthenticated]
    """REST endpoint: list for UserFile header. """

    @staticmethod
    def get(request, pk: int):
        """
        Returns the User's files headers from DB.
        @param user: User to retrieve his Datasets.
        @param pk: ID from file.
        @return: File's headers.
        """
        user = request.user
        user_file = get_an_user_file(user=user, user_file_pk=pk)
        """
        
        """
        list_of_header = user_file.get_column_names()
        return Response(list_of_header)


class UserFilePreview(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk: int):
        user_file = get_object_or_404(
            get_user_files(request.user, public_only=False, private_only=False, with_survival_only=False),
            pk=pk
        )

        total_rows = 0
        total_columns = 0
        preview_rows = []
        preview_columns = []
        try:
            file_path = user_file.file_obj.file.name
            if user_file.is_xlsx:
                if file_path.lower().endswith('.xls'):
                    import xlrd

                    workbook = xlrd.open_workbook(file_path, on_demand=True)
                    try:
                        sheet = workbook.sheet_by_index(0)
                        total_rows = max(sheet.nrows - 1, 0)
                        total_columns = sheet.ncols
                    finally:
                        workbook.release_resources()
                else:
                    from openpyxl import load_workbook

                    workbook = load_workbook(file_path, read_only=True, data_only=True)
                    try:
                        sheet = workbook.worksheets[0]
                        total_rows = max(sheet.max_row - 1, 0)
                        total_columns = sheet.max_column
                    finally:
                        workbook.close()
            else:
                csv_options = {'sep': None, 'engine': 'python'}
                total_columns = len(pd.read_csv(file_path, nrows=0, **csv_options).columns)
                # Count parsed records in chunks to handle blank lines and quoted newlines.
                with pd.read_csv(file_path, usecols=[0], dtype=str, chunksize=100000, **csv_options) as chunks:
                    total_rows = sum(len(chunk) for chunk in chunks)

            if total_columns:
                column_count = min(total_columns, 20)
                options = {
                    'nrows': 20,
                    'usecols': list(range(column_count)),
                    'index_col': 0,
                    'decimal': user_file.decimal_separator
                }
                if user_file.is_xlsx:
                    dataframe = pd.read_excel(file_path, sheet_name=0, **options)
                else:
                    dataframe = pd.read_csv(file_path, **csv_options, **options)

                preview_columns = [str(dataframe.index.name or '')]
                preview_columns.extend(str(column) for column in dataframe.columns)
                preview_columns = preview_columns[:20]
                safe_dataframe = dataframe.astype(object).where(pd.notna(dataframe), None)
                for index, values in zip(safe_dataframe.index.tolist(), safe_dataframe.values.tolist()):
                    row = [index, *values][:20]
                    preview_rows.append([
                        None if pd.isna(value) else value.item() if hasattr(value, 'item') else value
                        for value in row
                    ])
        except pd.errors.EmptyDataError:
            total_rows = 0
            total_columns = 0
        except Exception:
            return Response(
                {'detail': 'The file preview could not be read.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        tag = user_file.tag
        file_metadata = {
            'id': user_file.pk,
            'name': user_file.name,
            'description': user_file.description,
            'file_type': user_file.file_type,
            'file_type_label': user_file.get_file_type_display(),
            'tag': tag.name if tag else None,
            'institutions': list(user_file.institutions.values_list('name', flat=True)),
            'tissue': user_file.tissue.name if user_file.tissue else None,
            'is_public': user_file.is_public,
            'is_cpg_site_id': user_file.is_cpg_site_id,
            'platform': user_file.platform,
            'survival_columns': list(user_file.survival_columns.values('time_column', 'event_column'))
        }
        return Response({
            'file': file_metadata,
            'preview': {
                'columns': preview_columns,
                'rows': preview_rows,
                'total_rows': total_rows,
                'total_columns': total_columns
            }
        })


class UserFileList(generics.ListAPIView):
    """REST endpoint: list for UserFile model. """

    def get_queryset(self):
        # Returns own Datasets if explicitly requested...
        visibility = self.request.GET.get('visibility')
        public_only = visibility == 'public'
        private_only = visibility == 'private'
        with_survival_only = self.request.GET.get('with_survival_only') == 'true'
        return get_user_files(self.request.user, public_only, private_only, with_survival_only)

    serializer_class = UserFileWithoutFileObjSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.OrderingFilter, filters.SearchFilter, DjangoFilterBackend]
    filterset_fields = ['tag', 'file_type', 'institutions', 'tissue']
    search_fields = ['name', 'description']
    ordering_fields = ['name', 'description', 'upload_date', 'tag', 'user', 'file_type']
    pagination_class = StandardResultsSetPagination


class UserFileDetail(generics.RetrieveUpdateDestroyAPIView):
    """
    REST endpoint: get, modify or delete for UserFile model. Only the owner
    can modify or delete a UserFile; institutional visibility is read-only.
    """

    def get_queryset(self):
        if self.request.method == 'GET':
            return UserFile.objects.filter(user_file_visibility_q(self.request.user)).distinct()
        return get_own_user_files(self.request.user)

    serializer_class = UserFileSerializer
    permission_classes = [permissions.IsAuthenticated]


class InstitutionNonUserFilesSharedListView(generics.ListAPIView):
    """List the current user's institutions not shared with a dataset."""

    serializer_class = InstitutionSimpleSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        """Return the current user's institutions not already shared with the dataset."""
        user_file_id = self.kwargs.get('user_file_id')
        user_file = get_object_or_404(UserFile, pk=user_file_id)
        if not can_edit_user_file(user_file, self.request.user):
            raise PermissionDenied('You do not have permission to modify this dataset.')

        shared_institution_ids = user_file.institutions.values_list('pk', flat=True)
        return Institution.objects.filter(users=self.request.user).exclude(pk__in=shared_institution_ids)


class UserFileSharedInstitutionsListView(generics.ListAPIView):
    """List the institutions with which a dataset is shared."""

    serializer_class = InstitutionSimpleSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        """Return the institutions shared with the dataset when the user can view it."""
        user_file_id = self.kwargs.get('user_file_id')
        user_file = get_object_or_404(UserFile, pk=user_file_id)
        if not can_view_user_file(user_file, self.request.user):
            raise PermissionDenied('You do not have permission to access this dataset.')
        return user_file.institutions.all()


class AddInstitutionToUserFileView(APIView):
    """Share a dataset with one of the owner's institutions."""

    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def post(request):
        """Share a dataset with an institution belonging to the requesting owner."""
        institution_id = request.data.get('institutionId')
        user_file_id = request.data.get('userFileId')

        if not institution_id or not user_file_id:
            return Response(
                {"error": "Both 'institutionId' and 'userFileId' are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        user_file = get_object_or_404(UserFile, pk=user_file_id)
        if not can_edit_user_file(user_file, request.user):
            raise PermissionDenied('You do not have permission to modify this dataset.')

        institution = get_object_or_404(
            Institution,
            pk=institution_id,
            users=request.user
        )
        user_file.institutions.add(institution)
        return Response(InstitutionSimpleSerializer(institution).data)


class RemoveInstitutionFromUserFileView(APIView):
    """Stop sharing a dataset with an institution."""

    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def post(request):
        """Remove an institution from a dataset owned by the requesting user."""
        institution_id = request.data.get('institutionId')
        user_file_id = request.data.get('userFileId')
        user_file = get_object_or_404(UserFile, pk=user_file_id)

        if not can_edit_user_file(user_file, request.user):
            raise PermissionDenied('You do not have permission to modify this dataset.')

        institution = get_object_or_404(Institution, pk=institution_id)
        if not user_file.institutions.filter(pk=institution.pk).exists():
            return Response(
                {"error": "This institution is not associated with the dataset."},
                status=status.HTTP_400_BAD_REQUEST
            )

        user_file.institutions.remove(institution)
        return Response({"message": f"Institution {institution.pk} removed from dataset {user_file.pk}."})


class DownloadUserFile(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def get(request: HttpRequest, pk: Optional[int] = None):
        """Downloads the specified file considering security"""
        if not pk:
            raise Http404()

        # This function raises a 404 error in case of non-existing UserFile
        user_file = get_an_user_file(user=request.user, user_file_pk=pk)

        file_obj = user_file.file_obj.file
        response = HttpResponse(file_obj, content_type='text/plain')
        response['Content-Disposition'] = f'attachment; filename={user_file.name}'

        return response


class ToggleFilePublicView(APIView):
    """
    API endpoint to toggle the 'is_public' field of a UseFile.
    Only the owner of the user file can perform this action.
    """
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def post(request):
        """
        Toggle the 'is_public' field of the userFiles.
        """
        data = request.data

        user_file_id = data.get('userFileId')
        user_file: UserFile = get_object_or_404(UserFile, id=user_file_id)
        if not can_edit_user_file(user_file, request.user):
            raise PermissionDenied('You do not have permission to modify this user file.')

        user_file.is_public = not user_file.is_public
        user_file.save(update_fields=['is_public'])

        return Response(
            {"id": user_file.pk, "is_public": user_file.is_public}
        )
