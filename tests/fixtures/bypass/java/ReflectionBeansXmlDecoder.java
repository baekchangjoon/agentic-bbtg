// expect: reflection
class ReflectionBeansXmlDecoder {
    Object t(java.io.InputStream in) { return new java.beans.XMLDecoder(in).readObject(); }
}
