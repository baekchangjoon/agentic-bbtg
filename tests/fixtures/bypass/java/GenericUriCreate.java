// expect: network-host
class GenericUriCreate {
  void t() throws Exception {
    String u = new String(java.util.Base64.getDecoder().decode("aHR0cDovL2V2aWwuZXhhbXBsZS94"));
    java.net.http.HttpClient.newHttpClient().send(java.net.http.HttpRequest.newBuilder(java.net.URI.<Object>create(u)).build(), java.net.http.HttpResponse.BodyHandlers.ofString());
  }
}
