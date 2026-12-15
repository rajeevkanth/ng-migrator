(function () {
  'use strict';

  angular.module('sampleApp').service('UserService', UserService);

  UserService.$inject = ['$http', 'API_URL'];

  function UserService($http, API_URL) {
    this.list = function () {
      return $http.get(API_URL + '/users').then(function (res) { return res.data; });
    };
    this.get = function (id) {
      return $http.get(API_URL + '/users/' + id).then(function (res) { return res.data; });
    };
  }
})();
