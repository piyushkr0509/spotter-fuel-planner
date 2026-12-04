from django.urls import path
from fuel import views

urlpatterns = [
    path('', views.index, name='map'),
    path('api/v1/fuel-plans', views.fuel_plans, name='fuel-plans'),
    path('api/v1/demo-cases', views.demo_cases, name='demo-cases'),
]
