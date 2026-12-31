from django.core.wsgi import get_wsgi_application

from planner.catalog import load_catalog

application = get_wsgi_application()
load_catalog()
