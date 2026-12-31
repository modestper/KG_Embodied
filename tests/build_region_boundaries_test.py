import io
import unittest
from contextlib import redirect_stdout

from scripts.build_region_boundaries import build_voronoi_regions, polygon_point_count


class BuildRegionBoundariesTest(unittest.TestCase):
    def test_build_voronoi_regions_splits_city_bounds_without_overlap(self):
        grouped = {
            "left": [{"x": 0, "y": 0}, {"x": 0, "y": 100}],
            "right": [{"x": 100, "y": 0}, {"x": 100, "y": 100}],
        }

        regions = build_voronoi_regions(grouped, padding=0)

        self.assertEqual([region["region_id"] for region in regions], ["left", "right"])
        left_x = [point[0] for point in regions[0]["polygon"]]
        right_x = [point[0] for point in regions[1]["polygon"]]
        self.assertLessEqual(max(left_x), 50)
        self.assertGreaterEqual(min(right_x), 50)
        self.assertEqual(regions[0]["task_count"], 2)
        self.assertEqual(regions[1]["task_count"], 2)

    def test_build_voronoi_regions_simplifies_polygon_points_without_overlap(self):
        grouped = {
            "left": [{"x": 0, "y": 0}, {"x": 0, "y": 120}],
            "middle": [{"x": 120, "y": 0}, {"x": 120, "y": 120}],
            "right": [{"x": 240, "y": 0}, {"x": 240, "y": 120}],
        }

        unsimplified = build_voronoi_regions(grouped, padding=80, simplify_tolerance=0)
        simplified = build_voronoi_regions(grouped, padding=80, simplify_tolerance=50, overlap_threshold=0)

        self.assertEqual([region["region_id"] for region in simplified], ["left", "middle", "right"])
        self.assertLessEqual(polygon_point_count(simplified), polygon_point_count(unsimplified))
        self.assertTrue(all(len(region["polygon"]) >= 3 for region in simplified))

    def test_build_voronoi_regions_prints_point_count_stats(self):
        grouped = {
            "left": [{"x": 0, "y": 0}],
            "right": [{"x": 100, "y": 0}],
        }

        output = io.StringIO()
        with redirect_stdout(output):
            build_voronoi_regions(grouped, padding=0, simplify_tolerance=30, quiet=False)

        self.assertIn("Region boundary point counts:", output.getvalue())
        self.assertIn("left:", output.getvalue())


if __name__ == "__main__":
    unittest.main()
