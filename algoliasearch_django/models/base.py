import calendar
import datetime
import decimal
import json
import logging

from algoliasearch.http.exceptions import AlgoliaException

from ..settings import DEBUG


logger = logging.getLogger(__name__)


class RecordEncoder(json.JSONEncoder):
    """Preserve v3 record values for existing search indexes."""

    def default(self, obj):
        if isinstance(obj, decimal.Decimal):
            return float(obj)
        if isinstance(obj, datetime.datetime):
            return calendar.timegm(obj.utctimetuple())
        if type(obj).__str__ is not object.__str__:
            return str(obj)
        return super().default(obj)


class AlgoliaIndexError(Exception):
    """Something went wrong with an Algolia Index."""


class BaseAlgoliaIndex:

    # Use to specify the fields that should be included in the index.
    fields = ()

    # Use to specify the geo-fields that should be used for location search.
    # The attribute should be a callable that returns a tuple.
    geo_field = None

    # Use to specify the field that should be used for filtering by tag.
    tags = None

    # Use to specify the index to target on Algolia.
    index_name = None

    # Use to specify the settings of the index.
    settings = None

    # Used to specify if the instance should be indexed.
    # The attribute should be either:
    # - a callable that returns a boolean.
    # - a BooleanField
    # - a boolean property or attribute
    should_index = None

    def __init__(self, client, settings):
        self.__client = client
        self._named_fields = {}
        self._translate_fields = {}

        if self.settings is None:  # Only set settings if the actual index class does not define some
            self.settings = {}

        if isinstance(self.fields, str):
            self.fields = (self.fields,)
        elif isinstance(self.fields, (list, tuple, set)):
            self.fields = tuple(self.fields)
        else:
            raise AlgoliaIndexError('Fields must be a str, list, tuple or set')

    def _init_index(self, settings):

        tmp_index_name = '{index_name}_tmp'.format(index_name=self.index_name)

        if 'INDEX_PREFIX' in settings:
            self.index_name = settings['INDEX_PREFIX'] + '_' + self.index_name
            tmp_index_name = '{index_prefix}_{tmp_index_name}'.format(
                tmp_index_name=tmp_index_name,
                index_prefix=settings['INDEX_PREFIX']
            )
        if 'INDEX_SUFFIX' in settings:
            self.index_name += '_' + settings['INDEX_SUFFIX']
            tmp_index_name = '{tmp_index_name}_{index_suffix}'.format(
                tmp_index_name=tmp_index_name,
                index_suffix=settings['INDEX_SUFFIX']
            )

        self.tmp_index_name = tmp_index_name

    @staticmethod
    def _validate_geolocation(geolocation):
        """
        Make sure we have the proper geolocation format.
        """
        if set(geolocation) != {'lat', 'lng'}:
            raise AlgoliaIndexError(
                'Invalid geolocation format, requires "lat" and "lng" keys only got {}'.format(
                    geolocation
                )
            )

    def get_raw_record(self, instance, update_fields=None):
        """
        Gets the raw record.

        If `update_fields` is set, the raw record will be build with only
        the objectID and the given fields. Also, `_geoloc` and `_tags` will
        not be included.
        """
        tmp = {'objectID': self.objectID(instance)}

        if update_fields:
            if isinstance(update_fields, str):
                update_fields = (update_fields,)

            for elt in update_fields:
                key = self._translate_fields.get(elt, None)
                if key:
                    tmp[key] = self._named_fields[key](instance)
        else:
            for key, value in self._named_fields.items():
                tmp[key] = value(instance)

            if self.geo_field:
                loc = self.geo_field(instance)

                if isinstance(loc, tuple):
                    tmp['_geoloc'] = {'lat': loc[0], 'lng': loc[1]}
                elif isinstance(loc, dict):
                    self._validate_geolocation(loc)
                    tmp['_geoloc'] = loc
                elif isinstance(loc, list):
                    [self._validate_geolocation(geo) for geo in loc]
                    tmp['_geoloc'] = loc

            if self.tags:
                if callable(self.tags):
                    tmp['_tags'] = self.tags(instance)
                if not isinstance(tmp['_tags'], list):
                    tmp['_tags'] = list(tmp['_tags'])

        return tmp

    def get_serialized_record(self, instance, update_fields=None):
        """Return the JSON-compatible record sent to Algolia."""
        record = self.get_raw_record(instance, update_fields=update_fields)
        return json.loads(json.dumps(record, cls=RecordEncoder))

    def _has_should_index(self):
        """Return True if this AlgoliaIndex has a should_index method or attribute"""
        return self.should_index is not None

    def _should_index(self, instance):
        """Return True if the object should be indexed (including when self.should_index is not set)."""
        if self._has_should_index():
            return self._should_really_index(instance)
        else:
            return True

    def _should_really_index(self, instance):
        raise NotImplementedError

    def save_record(self, instance, update_fields=None, **kwargs):
        """Saves the record.

        If `update_fields` is set, this method will use partial_update_object()
        and will update only the given fields (never `_geoloc` and `_tags`).

        For more information about partial_update_object:
        https://github.com/algolia/algoliasearch-client-python#update-an-existing-object-in-the-index
        """
        if not self._should_index(instance):
            # Should not index, but since we don't now the state of the
            # instance, we need to send a DELETE request to ensure that if
            # the instance was previously indexed, it will be removed.
            self.delete_record(instance)
            return

        try:
            obj = self.get_serialized_record(instance, update_fields)
            if update_fields:
                result = self.__client.partial_update_object(
                    self.index_name, str(obj['objectID']), obj, create_if_not_exists=False
                )
            else:
                result = self.__client.save_object(self.index_name, obj)
            logger.info('SAVE %s FROM %s', obj['objectID'], instance._meta.label)
            return result
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('%s FROM %s NOT SAVED: %s', obj['objectID'],
                               instance._meta.label, e)

    def delete_record(self, instance):
        """Deletes the record."""
        objectID = self.objectID(instance)
        try:
            self.__client.delete_object(self.index_name, str(objectID))
            logger.info('DELETE %s FROM %s', objectID, instance._meta.label)
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('%s FROM %s NOT DELETED: %s', objectID,
                               instance._meta.label, e)

    def update_records(self, qs, batch_size=1000, **kwargs):
        """
        Updates multiple records.

        This method is optimized for speed. It takes a QuerySet and the same
        arguments as QuerySet.update(). Optionnaly, you can specify the size
        of the batch send to Algolia with batch_size (default to 1000).

        >>> from algoliasearch_django import update_records
        >>> qs = MyModel.objects.filter(myField=False)
        >>> update_records(MyModel, qs, myField=True)
        >>> qs.update(myField=True)
        """
        tmp = {}
        for key, value in kwargs.items():
            name = self._translate_fields.get(key, None)
            if name:
                tmp[name] = value

        values = json.loads(json.dumps(tmp, cls=RecordEncoder))
        object_ids = qs.only(self.custom_objectID).values_list(
            self.custom_objectID, flat=True)
        self.__client.partial_update_objects(
            self.index_name,
            ({**values, 'objectID': object_id} for object_id in object_ids),
            create_if_not_exists=False,
            batch_size=batch_size,
        )

    def raw_search(self, query='', request_options=None):
        """Performs a search query and returns the parsed JSON."""
        if request_options is None:
            request_options = {}

        try:
            return self.__client.search_single_index(
                self.index_name, {**request_options, 'query': query}
            ).to_dict()
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('ERROR DURING SEARCH ON %s: %s', self.index_name, e)

    def get_settings(self):
        """Returns the settings of the index."""
        try:
            logger.info('GET SETTINGS ON %s', self.index_name)
            return self.__client.get_settings(self.index_name).to_dict()
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('ERROR DURING GET_SETTINGS ON %s: %s',
                               self.index_name, e)

    def set_settings(self):
        """Applies the settings to the index."""
        if not self.settings:
            return

        try:
            self.__client.set_settings(self.index_name, self.settings)
            logger.info('APPLY SETTINGS ON %s', self.index_name)
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('SETTINGS NOT APPLIED ON %s: %s',
                               self.index_name, e)

    def clear_objects(self):
        """Clears the index."""
        try:
            self.__client.clear_objects(self.index_name)
            logger.info('CLEAR INDEX %s', self.index_name)
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('%s NOT CLEARED: %s', self.index_name, e)

    def wait_task(self, task_id):
        try:
            self.__client.wait_for_task(self.index_name, task_id)
            logger.info('WAIT TASK %s', self.index_name)
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('%s NOT WAIT: %s', self.index_name, e)

    def reindex_all(self, batch_size=1000):
        """
        Reindex all the records.

        By default, this method use Model.objects.all() but you can implement
        a method `get_queryset` in your subclass. This can be used to optimize
        the performance (for example with select_related or prefetch_related).
        """
        client = self.__client
        tmp = self.tmp_index_name
        rules = []
        synonyms = []
        try:
            if client.index_exists(self.index_name):
                if not self.settings:
                    self.settings = client.get_settings(self.index_name).to_dict()
                client.browse_rules(self.index_name, lambda page: rules.extend(page.hits))
                client.browse_synonyms(self.index_name, lambda page: synonyms.extend(page.hits))

            # A replica cannot belong to both the live and temporary index.
            settings = self.settings.copy()
            for key in ('replicas', 'slaves'):
                if key in settings:
                    settings[key] = []
            if settings:
                response = client.set_settings(tmp, settings)
                client.wait_for_task(tmp, response.task_id)

            response = client.clear_objects(tmp)
            client.wait_for_task(tmp, response.task_id)
            records = (
                self.get_serialized_record(instance)
                for instance in self.get_queryset() if self._should_index(instance)
            )
            batches = client.save_objects(
                tmp, records, batch_size=batch_size, wait_for_tasks=True
            )
            counts = sum(len(batch.object_ids) for batch in batches)

            response = client.operation_index(tmp, {
                'operation': 'move', 'destination': self.index_name
            })
            client.wait_for_task(tmp, response.task_id)
            logger.info('MOVE INDEX %s TO %s', tmp, self.index_name)

            if settings != self.settings:
                response = client.set_settings(self.index_name, self.settings)
                client.wait_for_task(self.index_name, response.task_id)
            if rules:
                response = client.save_rules(self.index_name, rules, forward_to_replicas=True)
                client.wait_for_task(self.index_name, response.task_id)
            if synonyms:
                response = client.save_synonyms(self.index_name, synonyms, forward_to_replicas=True)
                client.wait_for_task(self.index_name, response.task_id)
            return counts
        except AlgoliaException as e:
            if DEBUG:
                raise e
            else:
                logger.warning('ERROR DURING REINDEXING %s: %s', self.index_name,
                               e)
