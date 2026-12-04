from django.db import models


class Station(models.Model):
    class CoordinateKind(models.TextChoices):
        STATION = "station", "Verified station point"
        UNMATCHED = "unmatched", "Unmatched"
        AMBIGUOUS = "ambiguous", "Ambiguous location"
        EXIT = "exit", "Highway exit"
        CITY_CENTROID = "city_centroid", "City centroid"

    opis_id = models.PositiveBigIntegerField(primary_key=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=120)
    state = models.CharField(max_length=2)
    price = models.DecimalField(max_digits=18, decimal_places=9)
    longitude = models.FloatField(null=True)
    latitude = models.FloatField(null=True)
    coordinate_source = models.CharField(max_length=60, blank=True)
    coordinate_kind = models.CharField(
        max_length=20, choices=CoordinateKind, default=CoordinateKind.UNMATCHED
    )
    source_id = models.CharField(max_length=512, blank=True)
    eligible = models.BooleanField(default=False)
    price_conflict = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["eligible", "latitude", "longitude"])]
