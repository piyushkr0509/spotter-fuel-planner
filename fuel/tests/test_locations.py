from unittest.mock import patch

from django.test import SimpleTestCase

from fuel.locations import is_us_point, state_polygons


class LocalBoundaryTests(SimpleTestCase):
    def test_bounds_filter_preserves_islands_and_holes(self):
        mainland = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]
        hole = [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]]
        island = [[20, 20], [21, 20], [21, 21], [20, 21], [20, 20]]
        boundaries = {'features': [{'geometry': {
            'type': 'MultiPolygon', 'coordinates': [[mainland, hole], [island]],
        }}]}
        state_polygons.cache_clear()
        try:
            with patch('fuel.locations.state_boundaries', return_value=boundaries):
                self.assertTrue(is_us_point(1, 1))
                self.assertFalse(is_us_point(5, 5))
                self.assertTrue(is_us_point(20.5, 20.5))
                self.assertFalse(is_us_point(15, 15))
        finally:
            state_polygons.cache_clear()
