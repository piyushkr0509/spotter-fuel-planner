from django.test import SimpleTestCase

from fuel.locations import is_us_point


class KeyFreeDemoTests(SimpleTestCase):
    def post(self, demo, start='Chicago, IL', finish='Denver, CO'):
        return self.client.post('/api/v1/fuel-plans', {
            'start': start, 'finish': finish, 'demo': demo,
        }, content_type='application/json')

    def test_recorded_trip_uses_bundled_station_sample_without_database(self):
        response = self.post('chicago-denver')
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['data_mode'], 'fixture')
        self.assertEqual(result['verification']['status'], 'fixture_verified')
        self.assertEqual(result['upstream_request_count'], 0)
        self.assertEqual([stop['opis_id'] for stop in result['stops']], [50, 323])
        self.assertEqual(result['totals']['estimated_spend'], 182.53)
        self.assertTrue(all(leg['road_miles'] <= 500 for leg in result['legs']))
        self.assertAlmostEqual(sum(leg['road_miles'] for leg in result['legs']), result['totals']['road_miles'], places=5)
        self.assertEqual(len(result['route']['features']), 3)

    def test_regression_is_an_actual_api_entry_point(self):
        response = self.post('regression')
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual([stop['gallons_bought'] for stop in result['stops']], [5, 45])
        self.assertEqual(result['totals']['estimated_spend'], 110)
        self.assertEqual(result['upstream_request_count'], 0)

    def test_gap_retains_route_without_claiming_a_fuel_plan(self):
        response = self.post('gap', 'Los Angeles, CA', 'Seattle, WA')
        self.assertEqual(response.status_code, 422)
        result = response.json()
        self.assertEqual(result['reason'], 'dataset_coverage_gap')
        self.assertEqual(result['route']['type'], 'FeatureCollection')
        self.assertIsNone(result['totals'])
        self.assertEqual(result['stops'], [])
        self.assertEqual(result['upstream_request_count'], 0)

    def test_demo_endpoints_cannot_be_silently_substituted(self):
        response = self.post('chicago-denver', start='Boston, MA')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['upstream_request_count'], 0)

    def test_state_polygons_include_noncontiguous_states_and_exclude_foreign_points(self):
        for point in [(-87.63, 41.88), (-149.9, 61.2), (-157.85, 21.30), (-77.04, 38.90)]:
            self.assertTrue(is_us_point(*point), point)
        for point in [(-79.38, 43.65), (-0.12, 51.5), (-117.04, 32.51)]:
            self.assertFalse(is_us_point(*point), point)
