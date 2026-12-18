// expect: network-host
class NetworkFqnHttpClientRequest {
  void t(String next) throws Exception {
    java.net.http.HttpClient.newHttpClient().send(
        java.net.http.HttpRequest.newBuilder(new java.net.URI(next)).build(),
        java.net.http.HttpResponse.BodyHandlers.ofString());
  }
}
