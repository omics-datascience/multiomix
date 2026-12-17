from django.test import TestCase, override_settings
from django.core.files.base import ContentFile
from io import BytesIO
from openpyxl import Workbook
from tissues.models import Tissue
from common.tests_utils import create_user_file
from user_files.models import UserFile
from user_files.models_choices import FileType, FileDecimalSeparator
import os
import tempfile
from django.contrib.auth.models import User
from django.urls import reverse
from rest_framework.test import APIClient

# Test user's password
USER_PASSWORD = 'test'


class ExperimentCommonsTestCase(TestCase):
    user: User

    # UserFiles
    with_dots: UserFile
    with_commas: UserFile
    non_numeric: UserFile

    @staticmethod
    def __get_file_path(filename: str) -> str:
        """
        Gets a File's path from a filename in the "test_files" directory
        @param filename: Filename to append
        @return: Absolute file's path
        """
        dir_name = os.path.dirname(__file__)
        return os.path.join(dir_name, f'tests_files/{filename}')

    def setUp(self):
        """Tests setup"""
        # Creates a test user
        self.user = User.objects.create_user(username='test_user', email='test@test.com', password=USER_PASSWORD)

        # UserFiles
        self.with_dots = create_user_file(
            self.__get_file_path('Data with dots.csv'),
            'Dots',
            FileType.MRNA,
            self.user
        )
        self.with_commas = create_user_file(
            self.__get_file_path('Data with commas.csv'),
            'Commas',
            FileType.MRNA,
            self.user
        )

        # TODO: implement
        self.non_numeric = create_user_file(
            self.__get_file_path('Non numeric.csv'),
            'Error',
            FileType.MRNA,
            self.user
        )

    def test_decimal_delimiter(self):
        """Test correct decimal separator inference"""
        self.assertEqual(self.with_dots.decimal_separator, FileDecimalSeparator.DOT)
        self.assertEqual(self.with_commas.decimal_separator, FileDecimalSeparator.COMMA)


class UserFilePreviewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='preview_user', password=USER_PASSWORD)
        self.other_user = User.objects.create_user(username='other_preview_user', password=USER_PASSWORD)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.media_settings = override_settings(MEDIA_ROOT=self.temp_dir.name)
        self.media_settings.enable()
        self.addCleanup(self.media_settings.disable)
        self.file_path = os.path.join(self.temp_dir.name, 'preview.csv')
        with open(self.file_path, 'w', encoding='utf-8', newline='') as file_obj:
            headers = ['gene'] + [f'sample_{column}' for column in range(24)]
            file_obj.write(','.join(headers) + '\n')
            for row in range(30):
                values = ['NA' if row == 0 and column == 0 else str(row + column) for column in range(24)]
                file_obj.write(','.join([f'gene_{row}'] + values) + '\n')
        self.user_file = create_user_file(self.file_path, 'Preview data', FileType.MRNA, self.user)
        small_path = os.path.join(self.temp_dir.name, 'small.csv')
        with open(small_path, 'w', encoding='utf-8', newline='') as file_obj:
            file_obj.write('gene,sample_1,sample_2,sample_3\n')
            file_obj.write('gene_1,1,2,3\n')
            file_obj.write('gene_2,4,5,6\n')
        self.small_file = create_user_file(small_path, 'Small preview data', FileType.MRNA, self.user)

    def create_preview_file(self, name, content):
        return UserFile.objects.create(
            user=self.user,
            name=name,
            file_type=FileType.MRNA,
            file_obj=ContentFile(content, name=name)
        )

    def test_preview_is_limited_to_twenty_rows_and_columns(self):
        response = self.client.get(reverse('user_file_preview', args=[self.user_file.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['preview']['total_rows'], 30)
        self.assertEqual(response.data['preview']['total_columns'], 25)
        self.assertEqual(len(response.data['preview']['rows']), 20)
        self.assertEqual(len(response.data['preview']['columns']), 20)
        self.assertTrue(all(len(row) == 20 for row in response.data['preview']['rows']))
        self.assertEqual(response.data['preview']['rows'][0][0], 'gene_0')
        self.assertIsNone(response.data['preview']['rows'][0][1])

    def test_preview_of_small_file_returns_all_available_cells(self):
        response = self.client.get(reverse('user_file_preview', args=[self.small_file.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['preview']['total_rows'], 2)
        self.assertEqual(response.data['preview']['total_columns'], 4)
        self.assertEqual(len(response.data['preview']['rows']), 2)
        self.assertEqual(len(response.data['preview']['columns']), 4)

    def test_other_users_cannot_read_private_file(self):
        self.client.force_authenticate(self.other_user)

        response = self.client.get(reverse('user_file_preview', args=[self.user_file.pk]))

        self.assertEqual(response.status_code, 404)

    def test_missing_file_returns_not_found(self):
        response = self.client.get(reverse('user_file_preview', args=[999999]))

        self.assertEqual(response.status_code, 404)

    def test_preview_requires_authentication(self):
        self.client.force_authenticate(user=None)

        response = self.client.get(reverse('user_file_preview', args=[self.user_file.pk]))

        self.assertEqual(response.status_code, 403)

    def test_preview_returns_singular_tissue(self):
        tissue, _ = Tissue.objects.get_or_create(name='Preview tissue', defaults={'code': 'preview_tissue'})
        self.small_file.tissue = tissue
        self.small_file.save(update_fields=['tissue'])

        response = self.client.get(reverse('user_file_preview', args=[self.small_file.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['file']['tissue'], tissue.name)

    def test_csv_counts_records_and_normalizes_null_index(self):
        file = self.create_preview_file('records.csv', b'gene,s1\n,1\n\n"G\n2",2\n')

        response = self.client.get(reverse('user_file_preview', args=[file.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['preview']['total_rows'], 2)
        self.assertEqual(response.data['preview']['total_columns'], 2)
        self.assertIsNone(response.data['preview']['rows'][0][0])
        self.assertEqual(response.data['preview']['rows'][1][0], 'G\n2')

    def test_excel_dimensions_and_preview_use_first_sheet(self):
        workbook = Workbook()
        workbook.active.append(['gene', 's1'])
        workbook.active.append(['G1', 1])
        other = workbook.create_sheet('Other')
        other.append(['gene', 's1', 's2'])
        other.append(['G2', 2, 3])
        other.append(['G3', 4, 5])
        workbook.active = 1
        content = BytesIO()
        workbook.save(content)
        file = self.create_preview_file('sheets.xlsx', content.getvalue())

        response = self.client.get(reverse('user_file_preview', args=[file.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['preview']['total_rows'], 1)
        self.assertEqual(response.data['preview']['total_columns'], 2)
        self.assertEqual(response.data['preview']['rows'], [['G1', 1]])
